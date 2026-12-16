"""Digest schedule route: invalid timezones are rejected instead of silently becoming UTC."""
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
    user = User(email="digest@example.com", name="Digest User")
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


def test_invalid_timezone_is_rejected_and_nothing_saved(ctx):
    client, db, user = ctx
    resp = client.put(
        "/api/digest/schedules/daily_digest",
        json={"hour": 8, "minute": 0, "timezone": "Mars/Olympus"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Choose a valid IANA timezone, such as America/New_York."
    assert db.query(UserSchedule).filter(UserSchedule.user_id == user.id).count() == 0


def test_valid_timezone_is_saved(ctx):
    client, _db, _user = ctx
    resp = client.put(
        "/api/digest/schedules/daily_digest",
        json={"hour": 8, "minute": 0, "timezone": "Europe/Athens"},
    )
    assert resp.status_code == 200

    daily = client.get("/api/digest/schedules").json()["daily"]
    assert daily["timezone"] == "Europe/Athens"
    assert daily["hour"] == 8


def test_weekly_without_day_of_week_is_rejected(ctx):
    client, db, user = ctx
    resp = client.put(
        "/api/digest/schedules/weekly_digest",
        json={"hour": 8, "minute": 0, "timezone": "Europe/Athens"},
    )
    assert resp.status_code == 400
    assert db.query(UserSchedule).filter(UserSchedule.user_id == user.id).count() == 0


@pytest.mark.parametrize(
    "tz_name",
    # "America"/"Etc" are folders in the tz database and made ZoneInfo raise
    # IsADirectoryError (a 500 before); the long name raises OSError.
    ["America", "Etc", "", "../etc/passwd", "A" * 300],
)
def test_digest_rejects_bad_timezone_names_with_400(ctx, tz_name):
    client, db, user = ctx
    resp = client.put(
        "/api/digest/schedules/daily_digest",
        json={"hour": 8, "minute": 0, "timezone": tz_name},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Choose a valid IANA timezone, such as America/New_York."
    assert db.query(UserSchedule).filter(UserSchedule.user_id == user.id).count() == 0


def test_watchlist_rejects_timezone_folder_name_with_400(ctx):
    client, _db, _user = ctx
    resp = client.put("/api/watchlist/notifications", json={"enabled": True, "timezone": "America"})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Choose a valid IANA timezone, such as America/New_York."


def test_digest_still_accepts_europe_athens(ctx):
    client, _db, _user = ctx
    resp = client.put(
        "/api/digest/schedules/daily_digest",
        json={"hour": 8, "minute": 0, "timezone": "Europe/Athens"},
    )
    assert resp.status_code == 200
    assert resp.json()["timezone"] == "Europe/Athens"


# T-487: user_focus_tickers had no limit; a 20 MB list was saved and copied
# into every brief.
def test_focus_tickers_over_20_is_422_and_nothing_saved(ctx):
    client, db, user = ctx
    tickers = [f"T{i}" for i in range(21)]
    resp = client.put(
        "/api/digest/schedules/daily_digest",
        json={"hour": 8, "minute": 0, "metadata": {"user_focus_tickers": tickers}},
    )
    assert resp.status_code == 422
    assert db.query(UserSchedule).filter(UserSchedule.user_id == user.id).count() == 0


def test_focus_ticker_bad_symbol_is_422_and_nothing_saved(ctx):
    client, db, user = ctx
    resp = client.put(
        "/api/digest/schedules/daily_digest",
        json={"hour": 8, "minute": 0, "metadata": {"user_focus_tickers": ["AAPL", "<SCRIPT>"]}},
    )
    assert resp.status_code == 422
    assert db.query(UserSchedule).filter(UserSchedule.user_id == user.id).count() == 0


def test_focus_tickers_are_upper_cased_and_deduplicated(ctx):
    client, _db, _user = ctx
    resp = client.put(
        "/api/digest/schedules/daily_digest",
        json={"hour": 8, "minute": 0, "metadata": {"user_focus_tickers": [" aapl", "AAPL", "msft"]}},
    )
    assert resp.status_code == 200
    assert resp.json()["metadata"]["user_focus_tickers"] == ["AAPL", "MSFT"]
    daily = client.get("/api/digest/schedules").json()["daily"]
    assert daily["metadata"]["user_focus_tickers"] == ["AAPL", "MSFT"]


def test_twenty_focus_tickers_with_duplicates_is_accepted(ctx):
    client, _db, _user = ctx
    tickers = [f"T{i}" for i in range(20)] + ["t0"]
    resp = client.put(
        "/api/digest/schedules/daily_digest",
        json={"hour": 8, "minute": 0, "metadata": {"user_focus_tickers": tickers}},
    )
    assert resp.status_code == 200
    assert len(resp.json()["metadata"]["user_focus_tickers"]) == 20


def _store_oversized_row(db, user):
    import json

    stored = ["<SCRIPT>", "aapl", "AAPL", 5] + [f"T{i}" for i in range(30)]
    row = UserSchedule(
        user_id=user.id,
        schedule_type="daily_digest",
        enabled=True,
        cron_expression="0 8 * * *",
        timezone=None,
        metadata_json=json.dumps({"user_focus_tickers": stored}),
    )
    db.add(row)
    db.commit()
    return row


def test_stored_oversized_list_is_trimmed_on_get(ctx):
    # Rows saved before the limit aren't migrated; reading them must not 500.
    client, db, user = ctx
    _store_oversized_row(db, user)
    resp = client.get("/api/digest/schedules")
    assert resp.status_code == 200
    got = resp.json()["daily"]["metadata"]["user_focus_tickers"]
    assert got == ["AAPL"] + [f"T{i}" for i in range(19)]


def test_scheduler_trims_stored_oversized_list(ctx, monkeypatch):
    import asyncio

    from services import scheduler

    _client, db, user = ctx
    _store_oversized_row(db, user)
    seen: list = []

    async def _fake_store(_db, _user_id, **kwargs):
        seen.append(kwargs.get("user_focus_tickers"))
        return None, {}, None, kwargs.get("digest_date")

    monkeypatch.setattr(scheduler, "run_and_store_digest", _fake_store)
    monkeypatch.setattr(scheduler, "SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(scheduler, "_should_run_now", lambda *a, **k: True)

    asyncio.run(scheduler.run_scheduled_jobs())

    assert seen == [["AAPL"] + [f"T{i}" for i in range(19)]]
