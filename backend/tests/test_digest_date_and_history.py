"""Digest: bad dates are refused before charging, and history counts only real briefs.

GET /api/digest?date= used to go unchecked until the agent parsed it, after the
20-token charge. And /digest/history/dates counted failed or still-running runs
that get_digests_for_date never returns, so BriefPage could open an empty day.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_engine.briefing_agent as briefing_agent
import database
from auth import get_current_user
from database import Base
from models.db_models import Execution, Report, User
from routers import digest as digest_router
from services import digest_service, report_service, token_service


@pytest.fixture
def client(monkeypatch):
    charges: list[str] = []
    runs: list[dict] = []

    def _fake_deduct(user_id, subject_id, db):
        charges.append(subject_id)
        return True, 42

    def _fake_run_digest(**kwargs):
        runs.append(kwargs)
        raise AssertionError("agent must not run for a bad date")

    monkeypatch.setattr(token_service, "deduct_for_digest", _fake_deduct)
    monkeypatch.setattr(briefing_agent, "run_digest", _fake_run_digest)
    monkeypatch.setattr(report_service, "save_report", lambda *a, **k: None)
    monkeypatch.setattr(report_service, "update_execution_status", lambda *a, **k: None)
    monkeypatch.setattr(digest_router, "get_share_url", lambda _id: None)

    app = FastAPI()
    app.include_router(digest_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, email=None)
    app.dependency_overrides[database.get_db] = lambda: None
    return TestClient(app), charges, runs


@pytest.mark.parametrize("bad", ["2026-13-45", "11/16/2026", "2026-02-30", "2026-1-5", ""])
def test_bad_date_is_400_without_charge(client, bad):
    c, charges, runs = client
    r = c.get("/api/digest", params={"date": bad})
    assert r.status_code == 400
    assert "YYYY-MM-DD" in r.json()["detail"]
    assert charges == []
    assert runs == []


def _patch_store(monkeypatch):
    calls: list[dict] = []

    async def _fake_store(db, user_id, **kwargs):
        calls.append(kwargs)
        result = SimpleNamespace(
            narrative="n",
            what_to_watch="w",
            digest_date=kwargs["digest_date"],
            priority_tickers=[],
        )
        return result, {}, None, kwargs["digest_date"]

    monkeypatch.setattr(digest_router, "run_and_store_digest", _fake_store)
    return calls


@pytest.mark.parametrize("bad", ["Not/AZone", "America", "", "x" * 64])
def test_digest_bad_timezone_is_400_and_not_charged(client, monkeypatch, bad):
    # A typo used to fall back to UTC and bill 20 tokens for the wrong day.
    c, _charges, _runs = client
    calls = _patch_store(monkeypatch)
    r = c.get("/api/digest", params={"timezone": bad})
    assert r.status_code == 400
    assert "IANA timezone" in r.json()["detail"]
    assert calls == []


def test_digest_valid_timezone_uses_that_zones_today(client, monkeypatch):
    from zoneinfo import ZoneInfo

    c, _charges, _runs = client
    calls = _patch_store(monkeypatch)
    r = c.get("/api/digest", params={"timezone": "Pacific/Kiritimati"})
    assert r.status_code == 200
    assert len(calls) == 1
    # Kiritimati is UTC+14, so its "today" is often not UTC's; compare to the zone.
    expected = datetime.now(ZoneInfo("Pacific/Kiritimati")).date().isoformat()
    assert calls[0]["digest_date"] == expected


def test_skill_md_weekly_slot_is_end_date_not_start():
    text = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
    assert "week's start date" not in text
    assert "/api/digest/history/dates" in text


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add(User(id=1, email="b@example.com", hashed_password="x"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _add_run(db, ex_id, slot, created_at, status, with_report):
    db.add(
        Execution(
            id=ex_id,
            execution_type="daily_digest",
            subject_type="user_date",
            subject_id=f"1:{slot}",
            creator_id=1,
            created_at=created_at,
            status=status,
        )
    )
    if with_report:
        db.add(Report(execution_id=ex_id, report_type="daily_digest", content="brief", created_at=created_at))
    db.commit()


def test_history_counts_only_completed_briefs(db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = now.date().isoformat()
    _add_run(db, 1, today, now, "completed", True)
    _add_run(db, 2, today, now, "failed", False)
    _add_run(db, 3, today, now, "running", False)

    dates, counts = digest_service.get_digest_dates(db, 1, 7)
    briefs = digest_service.get_digests_for_date(db, 1, today)

    assert counts == {today: 1}
    assert dates == [today]
    assert len(briefs) == counts[today]


def test_day_with_only_failed_run_is_not_listed(db):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = now.date().isoformat()
    _add_run(db, 1, today, now, "failed", False)
    # A failed run that somehow kept a report still is not a finished brief.
    _add_run(db, 2, f"w:{today}", now, "failed", True)

    dates, counts = digest_service.get_digest_dates(db, 1, 7)

    assert dates == []
    assert counts == {}
    assert digest_service.get_digests_for_date(db, 1, today) == []


@pytest.fixture
def route_db():
    # Sync routes run in a worker thread, so the shared in-memory database
    # needs one pooled connection that any thread may use.
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add(User(id=1, email="b@example.com", hashed_password="x"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _history_client(db):
    app = FastAPI()
    app.include_router(digest_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email=None)
    app.dependency_overrides[database.get_db] = lambda: db
    return TestClient(app)


@pytest.mark.parametrize(
    "day, tz",
    [
        # No next day exists after 9999-12-31.
        ("9999-12-31", "America/New_York"),
        # Local midnight east of UTC is before year 1 in UTC.
        ("0001-01-01", "Asia/Tokyo"),
    ],
)
def test_history_at_calendar_edge_is_400(route_db, day, tz):
    resp = _history_client(route_db).get(f"/api/digest/history/{day}", params={"timezone": tz})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Date is out of range"


def test_history_normal_date_with_timezone_still_works(route_db):
    created = datetime(2026, 11, 16, 15, 0)  # 10:00 in New York
    _add_run(route_db, 1, "2026-11-16", created, "completed", True)
    resp = _history_client(route_db).get(
        "/api/digest/history/2026-11-16", params={"timezone": "America/New_York"}
    )
    assert resp.status_code == 200
    assert len(resp.json()["briefs"]) == 1


# T-487: the focus list had no limit and was billed and copied into the brief.
@pytest.mark.parametrize(
    "tickers",
    [[f"T{i}" for i in range(21)], ["AAPL", "<SCRIPT>"]],
    ids=["21-items", "script-tag"],
)
def test_digest_bad_focus_tickers_is_422_and_not_charged(client, monkeypatch, tickers):
    c, charges, runs = client
    calls = _patch_store(monkeypatch)
    r = c.get("/api/digest", params={"user_focus_tickers": tickers})
    assert r.status_code == 422
    assert calls == []
    assert charges == []
    assert runs == []


def test_digest_focus_tickers_are_upper_cased_and_deduplicated(client, monkeypatch):
    c, _charges, _runs = client
    calls = _patch_store(monkeypatch)
    r = c.get("/api/digest", params={"user_focus_tickers": ["aapl", "AAPL", "msft"]})
    assert r.status_code == 200
    assert calls[0]["user_focus_tickers"] == ["AAPL", "MSFT"]


# A new brief can only be made for today. Past dates used to be charged and fed
# today's live quotes and movers; future dates were charged for an all-empty brief.
def _pin_today(monkeypatch, day):
    monkeypatch.setattr(digest_router, "_today_for_timezone", lambda _tz: day)


def test_future_digest_date_is_400_and_not_charged(client, monkeypatch):
    c, charges, runs = client
    _pin_today(monkeypatch, "2026-12-17")
    calls = _patch_store(monkeypatch)
    lookups: list = []
    monkeypatch.setattr(digest_router, "find_reusable_brief", lambda *a, **k: lookups.append(1))
    r = c.get("/api/digest", params={"date": "2026-12-25", "fresh": "true"})
    assert r.status_code == 400
    assert r.json()["detail"] == digest_router.DIGEST_TODAY_ONLY_DETAIL
    assert "/api/digest/history" in r.json()["detail"]
    assert charges == [] and runs == [] and calls == [] and lookups == []


@pytest.mark.parametrize("span", ["daily", "weekly"])
def test_past_digest_date_is_400_and_not_charged(client, monkeypatch, span):
    c, charges, runs = client
    _pin_today(monkeypatch, "2026-12-17")
    calls = _patch_store(monkeypatch)
    lookups: list = []
    monkeypatch.setattr(digest_router, "find_reusable_brief", lambda *a, **k: lookups.append(1))
    r = c.get("/api/digest", params={"date": "2026-11-16", "span": span})
    assert r.status_code == 400
    assert r.json()["detail"] == digest_router.DIGEST_TODAY_ONLY_DETAIL
    assert charges == [] and runs == [] and calls == [] and lookups == []


@pytest.mark.parametrize("day", ["2026-12-16", "2026-12-17", "2026-12-18"])
def test_today_and_one_day_either_side_still_runs(client, monkeypatch, day):
    # One day of slack: the browser's clock or zone can be a day off the server's
    # view of that zone right around midnight.
    c, _charges, _runs = client
    _pin_today(monkeypatch, "2026-12-17")
    calls = _patch_store(monkeypatch)
    r = c.get("/api/digest", params={"date": day, "timezone": "Pacific/Kiritimati"})
    assert r.status_code == 200
    assert calls[0]["digest_date"] == day


def test_two_days_off_is_400(client, monkeypatch):
    c, _charges, _runs = client
    _pin_today(monkeypatch, "2026-12-17")
    calls = _patch_store(monkeypatch)
    for day in ("2026-12-15", "2026-12-19"):
        assert c.get("/api/digest", params={"date": day}).status_code == 400
    assert calls == []


def test_today_check_uses_request_timezone(client, monkeypatch):
    from zoneinfo import ZoneInfo

    c, _charges, _runs = client
    calls = _patch_store(monkeypatch)
    today = datetime.now(ZoneInfo("Pacific/Kiritimati")).date().isoformat()
    r = c.get("/api/digest", params={"date": today, "timezone": "Pacific/Kiritimati"})
    assert r.status_code == 200
    assert calls[0]["digest_date"] == today


def test_history_for_past_date_still_works_with_today_rule(route_db):
    created = datetime(2026, 11, 16, 15, 0)
    _add_run(route_db, 1, "2026-11-16", created, "completed", True)
    r = _history_client(route_db).get("/api/digest/history/2026-11-16")
    assert r.status_code == 200
    assert len(r.json()["briefs"]) == 1
