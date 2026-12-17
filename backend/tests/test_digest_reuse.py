"""GET /api/digest hands back today's stored brief free; fresh=true makes and charges a new one.

Every call used to charge 20 tokens and run the agent again, so re-opening the
Brief page or a client/proxy retry paid twice for the same brief.
"""

from __future__ import annotations

import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_engine.briefing_agent as briefing_agent
import database
from auth import get_current_user
from database import Base
from models.db_models import Execution, Report, User
from routers import digest as digest_router
from services import info_fetcher, report_service, token_service

DAY = "2026-11-16"


@pytest.fixture(autouse=True)
def _today_is_fixed_day(monkeypatch):
    # GET /api/digest makes briefs only for today (T-553); pin "today" to the
    # fixed date these tests use.
    monkeypatch.setattr(digest_router, "_today_for_timezone", lambda _tz: DAY)


def _result(n):
    return SimpleNamespace(
        narrative=f"Brief number {n}.",
        what_to_watch="CPI on Thursday.",
        digest_date=DAY,
        priority_tickers=["AAPL"],
        important_events=[],
        span_type="daily",
        span_label="Daily",
        references=[],
        resources=None,
        agent_steps=None,
        focus_snapshot=None,
    )


@pytest.fixture
def env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    db.add(User(id=1, email="b@example.com", hashed_password="x"))
    db.commit()

    charges: list[str] = []
    runs: list[dict] = []

    def _deduct(user_id, subject_id, _db):
        charges.append(subject_id)
        ex = Execution(
            execution_type="daily_digest",
            subject_type="user_date",
            subject_id=subject_id,
            creator_id=user_id,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status="running",
        )
        db.add(ex)
        db.commit()
        return True, ex.id

    def _run(**kw):
        runs.append(kw)
        return _result(len(runs))

    def _save(execution_id, report_type, content="", metadata=None):
        import json

        db.add(
            Report(
                execution_id=execution_id,
                report_type=report_type,
                content=content,
                metadata_json=json.dumps(metadata or {}),
            )
        )
        db.commit()

    def _status(execution_id, status, **kw):
        db.query(Execution).filter(Execution.id == execution_id).update({"status": status})
        db.commit()

    monkeypatch.setattr(token_service, "deduct_for_digest", _deduct)
    monkeypatch.setattr(token_service, "refund_for_failed_digest", lambda execution_id, db: True)
    monkeypatch.setattr(briefing_agent, "run_digest", _run)
    monkeypatch.setattr(info_fetcher, "get_info_fetcher", lambda: None)
    monkeypatch.setattr(report_service, "save_report", _save)
    monkeypatch.setattr(report_service, "update_execution_status", _status)
    monkeypatch.setattr(digest_router, "get_share_url", lambda _id: None)

    app = FastAPI()
    app.include_router(digest_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email=None)
    app.dependency_overrides[database.get_db] = lambda: db
    yield SimpleNamespace(client=TestClient(app), db=db, charges=charges, runs=runs)
    db.close()
    engine.dispose()


def _get(env, **params):
    r = env.client.get("/api/digest", params={"date": DAY, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_second_get_with_same_options_reuses_and_charges_once(env):
    opts = {"user_note": "watch rates", "user_focus_tickers": ["aapl", "msft"]}
    first = _get(env, **opts)
    second = _get(env, **opts)

    assert first["reused"] is False
    assert second["reused"] is True
    assert second["execution_id"] == first["execution_id"]
    assert second["narrative"] == first["narrative"]
    assert second["created_at"]
    assert second["user_focus_tickers"] == ["AAPL", "MSFT"]
    assert len(env.charges) == 1
    assert len(env.runs) == 1


def test_fresh_true_charges_again_and_makes_a_new_brief(env):
    first = _get(env)
    second = _get(env, fresh="true")

    assert second["reused"] is False
    assert second["execution_id"] != first["execution_id"]
    assert len(env.charges) == 2
    assert len(env.runs) == 2

    # A later normal read gets the newest one.
    third = _get(env)
    assert third["reused"] is True
    assert third["execution_id"] == second["execution_id"]
    assert len(env.charges) == 2


@pytest.mark.parametrize(
    "first_opts, second_opts",
    [
        ({"user_focus_tickers": ["AAPL"]}, {"user_focus_tickers": ["MSFT"]}),
        ({"user_note": "rates"}, {"user_note": "earnings"}),
        ({}, {"user_note": "rates"}),
        ({}, {"narrative_style": "concise"}),
    ],
    ids=["focus", "note", "note-added", "style"],
)
def test_different_options_make_a_new_brief(env, first_opts, second_opts):
    first = _get(env, **first_opts)
    second = _get(env, **second_opts)

    assert second["reused"] is False
    assert second["execution_id"] != first["execution_id"]
    assert len(env.charges) == 2


def test_weekly_slot_does_not_reuse_daily_brief(env):
    _get(env)
    weekly = _get(env, span="weekly")
    assert weekly["reused"] is False
    assert len(env.charges) == 2


def test_failed_earlier_brief_is_not_reused(env):
    first = _get(env)
    env.db.query(Execution).filter(Execution.id == first["execution_id"]).update({"status": "failed"})
    env.db.commit()

    second = _get(env)
    assert second["reused"] is False
    assert second["execution_id"] != first["execution_id"]
    assert len(env.charges) == 2


# --- A second request while the same brief is still being made -------------
# Two tabs, an API retry, or a click during the scheduled run each paid 20
# tokens and ran the pipeline again, because the charge only checked the
# balance and only finished briefs were reused.


def _block_first_run(env, monkeypatch):
    """Make the first pipeline run wait on an Event; later runs finish at once."""
    started = threading.Event()
    release = threading.Event()

    def _run(**kw):
        env.runs.append(kw)
        if len(env.runs) == 1:
            started.set()
            assert release.wait(10), "test never released the first run"
        return _result(len(env.runs))

    monkeypatch.setattr(briefing_agent, "run_digest", _run)
    return started, release


def _start_in_thread(env, **params):
    box = {}

    def _go():
        box["response"] = env.client.get("/api/digest", params={"date": DAY, **params})

    t = threading.Thread(target=_go)
    t.start()
    return t, box


@pytest.mark.parametrize("second_params", [{}, {"fresh": "true"}], ids=["plain", "fresh"])
def test_overlapping_get_for_same_slot_gets_409_and_charges_once(env, monkeypatch, second_params):
    started, release = _block_first_run(env, monkeypatch)
    t, box = _start_in_thread(env)
    try:
        assert started.wait(10)
        second = env.client.get("/api/digest", params={"date": DAY, **second_params})
        assert second.status_code == 409, second.text
        assert second.json()["detail"] == (
            "Your brief for this day is still being made. Try again in a minute."
        )
        assert int(second.headers["Retry-After"]) > 0
        assert len(env.charges) == 1
        assert len(env.runs) == 1
    finally:
        release.set()
        t.join(10)

    assert box["response"].status_code == 200, box["response"].text
    first = box["response"].json()

    # Once the first is finished, the same request gets it back free.
    third = _get(env)
    assert third["reused"] is True
    assert third["execution_id"] == first["execution_id"]
    assert len(env.charges) == 1
    assert len(env.runs) == 1


def test_overlapping_get_for_other_slot_is_not_blocked(env, monkeypatch):
    started, release = _block_first_run(env, monkeypatch)
    t, box = _start_in_thread(env)
    try:
        assert started.wait(10)
        weekly = _get(env, span="weekly")
        other_day = _get(env, date="2026-11-17")
        assert weekly["reused"] is False
        assert other_day["reused"] is False
    finally:
        release.set()
        t.join(10)
    assert box["response"].status_code == 200, box["response"].text
    assert len(env.charges) == 3


def _running_execution(env, created_at):
    env.db.add(
        Execution(
            execution_type="daily_digest",
            subject_type="user_date",
            subject_id=f"1:{DAY}",
            creator_id=1,
            created_at=created_at,
            status="running",
        )
    )
    env.db.commit()


def test_get_while_a_running_digest_execution_exists_gets_409(env):
    # E.g. the scheduler's run, or one that survived a restart.
    _running_execution(env, datetime.now(timezone.utc).replace(tzinfo=None))
    for params in ({}, {"fresh": "true"}):
        r = env.client.get("/api/digest", params={"date": DAY, **params})
        assert r.status_code == 409, r.text
        assert "Retry-After" in r.headers
    assert env.charges == []
    assert env.runs == []


def test_stuck_running_execution_does_not_block_forever(env):
    _running_execution(env, datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2))
    assert _get(env)["reused"] is False
    assert len(env.charges) == 1


def test_scheduler_path_skips_slot_already_being_made(env, monkeypatch):
    # The scheduler calls run_and_store_digest too, so it gets the same refusal
    # (before any charge) instead of paying for a second copy.
    import asyncio

    from services import digest_service

    _running_execution(env, datetime.now(timezone.utc).replace(tzinfo=None))
    with pytest.raises(digest_service.BriefInProgress):
        asyncio.run(
            digest_service.run_and_store_digest(env.db, 1, digest_date=DAY, span_type="daily")
        )
    assert env.charges == []
    # The claim is given back after the refusal.
    assert digest_service._try_claim_slot(1, DAY)
    digest_service._release_slot(1, DAY)
