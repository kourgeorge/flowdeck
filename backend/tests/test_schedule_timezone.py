"""Digest schedules report the zone the scheduler really runs them in.

A schedule stored with timezone None runs in DIGEST_DEFAULT_TIMEZONE, so the
Profile page must be told that zone instead of guessing the browser's.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from auth import get_current_user
from database import Base, get_db
from models.db_models import User, UserSchedule
from routers.schedule import router


@pytest.fixture
def ctx():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    user = User(email="tz@example.com", name="Tz User")
    db.add(user)
    db.commit()
    db.refresh(user)

    app = FastAPI()
    app.include_router(router)

    def _db():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(app) as client:
        yield client, db, user
    db.close()
    engine.dispose()


def _add_schedule(db, user, *, timezone, schedule_type="daily_digest", cron="0 8 * * *"):
    db.add(UserSchedule(
        user_id=user.id,
        schedule_type=schedule_type,
        enabled=True,
        cron_expression=cron,
        timezone=timezone,
    ))
    db.commit()


def test_null_timezone_reports_utc_by_default(ctx, monkeypatch):
    client, db, user = ctx
    monkeypatch.delenv("DIGEST_DEFAULT_TIMEZONE", raising=False)
    _add_schedule(db, user, timezone=None)

    daily = client.get("/api/digest/schedules").json()["daily"]
    assert daily["timezone"] is None
    assert daily["effective_timezone"] == "UTC"


def test_null_timezone_reports_configured_default(ctx, monkeypatch):
    client, db, user = ctx
    monkeypatch.setenv("DIGEST_DEFAULT_TIMEZONE", "America/New_York")
    _add_schedule(db, user, timezone=None, schedule_type="weekly_digest", cron="0 8 * * 0")

    weekly = client.get("/api/digest/schedules").json()["weekly"]
    assert weekly["timezone"] is None
    assert weekly["effective_timezone"] == "America/New_York"


def test_saved_timezone_is_the_effective_one(ctx, monkeypatch):
    client, db, user = ctx
    monkeypatch.setenv("DIGEST_DEFAULT_TIMEZONE", "America/New_York")
    _add_schedule(db, user, timezone="Europe/Athens")

    daily = client.get("/api/digest/schedules").json()["daily"]
    assert daily["effective_timezone"] == "Europe/Athens"
