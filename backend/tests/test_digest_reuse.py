"""GET /api/digest hands back today's stored brief free; fresh=true makes and charges a new one.

Every call used to charge 20 tokens and run the agent again, so re-opening the
Brief page or a client/proxy retry paid twice for the same brief.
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
