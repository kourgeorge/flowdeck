"""run_scheduled_jobs: the 15-minute loop that charges for and emails briefs (T-223).

Each brief costs tokens, so the loop marks a schedule as run *before* calling the
digest. If that order or the per-schedule error handling breaks, users get
charged twice in a day, or one user's failure stops everyone else's brief.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from models.db_models import User, UserSchedule
from services import scheduler
from services.digest_service import InsufficientDigestBalance

# 09:00 UTC is after the 08:00 schedule below, so every schedule is due.
FIXED_NOW = datetime(2026, 11, 17, 9, 0, tzinfo=timezone.utc)


class _FixedDatetime(datetime):
    """Stands in for services.scheduler.datetime so the loop never reads the real clock."""

    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW if tz is None else FIXED_NOW.astimezone(tz)


class _FakeDigest:
    def __init__(self, raise_for: dict[int, Exception] | None = None) -> None:
        self.raise_for = raise_for or {}
        self.calls: list[dict] = []

    async def __call__(self, db, user_id, **kwargs):
        self.calls.append({"user_id": user_id, **kwargs})
        if user_id in self.raise_for:
            raise self.raise_for[user_id]
        return {}, {}, f"exec-{user_id}", None

    def user_ids(self) -> list[int]:
        return [c["user_id"] for c in self.calls]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DIGEST_DEFAULT_TIMEZONE", "UTC")
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Session = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(scheduler, "SessionLocal", Session)
    monkeypatch.setattr(scheduler, "datetime", _FixedDatetime)

    emails: list[tuple[str, str]] = []

    def fake_send(execution_id, email):
        emails.append((execution_id, email))
        return True

    monkeypatch.setattr(scheduler, "send_daily_digest_email_to_user", fake_send)

    def install_digest(fake: _FakeDigest) -> _FakeDigest:
        monkeypatch.setattr(scheduler, "run_and_store_digest", fake)
        return fake

    yield {"Session": Session, "emails": emails, "install_digest": install_digest}
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def _add_user_with_schedule(Session, user_id: int, email: str, metadata_json: str | None = None) -> None:
    db = Session()
    db.add(User(id=user_id, email=email, hashed_password="x"))
    db.add(
        UserSchedule(
            user_id=user_id,
            schedule_type="daily_digest",
            enabled=True,
            cron_expression="0 8 * * *",
            timezone="UTC",
            metadata_json=metadata_json,
        )
    )
    db.commit()
    db.close()


def _last_executed(Session, user_id: int):
    db = Session()
    try:
        return db.query(UserSchedule).filter(UserSchedule.user_id == user_id).one().last_executed_at
    finally:
        db.close()


def _tick() -> None:
    asyncio.run(scheduler.run_scheduled_jobs())


def test_failing_schedule_does_not_block_the_next_one(env):
    Session = env["Session"]
    _add_user_with_schedule(Session, 1, "a@example.com")
    _add_user_with_schedule(Session, 2, "b@example.com")
    fake = env["install_digest"](_FakeDigest(raise_for={1: RuntimeError("boom")}))

    _tick()

    assert sorted(fake.user_ids()) == [1, 2]
    assert env["emails"] == [("exec-2", "b@example.com")]
    expected = FIXED_NOW.replace(tzinfo=None)
    assert _last_executed(Session, 1) == expected
    assert _last_executed(Session, 2) == expected


def test_second_tick_same_day_runs_nothing(env):
    Session = env["Session"]
    _add_user_with_schedule(Session, 1, "a@example.com")
    _add_user_with_schedule(Session, 2, "b@example.com")
    fake = env["install_digest"](_FakeDigest())

    _tick()
    _tick()

    assert sorted(fake.user_ids()) == [1, 2]
    assert len(env["emails"]) == 2


def test_insufficient_balance_is_not_retried_every_tick(env):
    Session = env["Session"]
    _add_user_with_schedule(Session, 1, "a@example.com")
    fake = env["install_digest"](_FakeDigest(raise_for={1: InsufficientDigestBalance("no tokens")}))

    _tick()
    _tick()

    assert fake.user_ids() == [1]
    assert env["emails"] == []


def test_user_without_email_is_skipped(env):
    # users.email is NOT NULL, so "no email" in practice is an empty string. The
    # query's isnot(None) filter lets it through; the later `not user.email`
    # check skips it, after the schedule was already marked as run.
    Session = env["Session"]
    _add_user_with_schedule(Session, 1, "")
    fake = env["install_digest"](_FakeDigest())

    _tick()

    assert fake.calls == []
    assert env["emails"] == []
    assert _last_executed(Session, 1) == FIXED_NOW.replace(tzinfo=None)


def test_bad_metadata_json_runs_with_defaults(env):
    Session = env["Session"]
    _add_user_with_schedule(Session, 1, "a@example.com", metadata_json="{not json")
    _add_user_with_schedule(
        Session, 2, "b@example.com", metadata_json='{"user_focus_tickers": "AAPL", "user_note": null}'
    )
    fake = env["install_digest"](_FakeDigest())

    _tick()

    by_user = {c["user_id"]: c for c in fake.calls}
    assert set(by_user) == {1, 2}
    for call in by_user.values():
        assert call["user_note"] is None
        assert call["user_focus_tickers"] is None
        assert call["span_type"] == "daily"
        assert call["digest_date"] == "2026-11-17"
