"""GET /api/digest emails a newly made brief and says what happened.

run_and_store_digest used to email every new brief, throw the result away and
log "Brief email sent" even when the send failed or no mail service was set
up. Users did not know the brief had been mailed and pressed "Email this
brief" for a second copy.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_engine.briefing_agent as briefing_agent
import database
from auth import get_current_user
from routers import digest as digest_router
from services import email_service, info_fetcher, report_service, token_service


@pytest.fixture(autouse=True)
def _today_is_fixed_day(monkeypatch):
    # GET /api/digest makes briefs only for today (T-553); pin "today" to the
    # fixed date these tests use.
    monkeypatch.setattr(digest_router, "_today_for_timezone", lambda _tz: "2026-11-16")


def _result():
    return SimpleNamespace(
        narrative="Markets were calm.",
        what_to_watch="CPI on Thursday.",
        digest_date="2026-11-16",
        priority_tickers=["AAPL"],
        important_events=[],
        span_type="daily",
        span_label="Daily",
        references=[],
        resources=None,
        agent_steps=None,
        focus_snapshot=None,
    )


def _patch(monkeypatch, deliver):
    calls = {"emails": [], "charges": []}

    def _deduct(user_id, subject_id, db):
        calls["charges"].append(subject_id)
        return True, 42

    monkeypatch.setattr(token_service, "deduct_for_digest", _deduct)
    monkeypatch.setattr(token_service, "refund_for_failed_digest", lambda execution_id, db: True)
    monkeypatch.setattr(briefing_agent, "run_digest", lambda **kw: _result())
    monkeypatch.setattr(info_fetcher, "get_info_fetcher", lambda: None)
    monkeypatch.setattr(report_service, "save_report", lambda execution_id, report_type, **kw: None)
    monkeypatch.setattr(report_service, "update_execution_status", lambda execution_id, status, **kw: None)
    monkeypatch.setattr(digest_router, "get_share_url", lambda execution_id: None)
    monkeypatch.setattr(digest_router, "find_reusable_brief", lambda *a, **kw: None)

    def _deliver(execution_id, user_email):
        calls["emails"].append((execution_id, user_email))
        return deliver()

    monkeypatch.setattr(email_service, "deliver_daily_digest_email_to_user", _deliver)

    def _no_old_send(*a, **kw):
        raise AssertionError("the bool wrapper hides the outcome; deliver must be used")

    monkeypatch.setattr(email_service, "send_daily_digest_email_to_user", _no_old_send)
    return calls


def _client(email="u@example.com"):
    app = FastAPI()
    app.include_router(digest_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, email=email)
    app.dependency_overrides[database.get_db] = lambda: None
    return TestClient(app)


@pytest.mark.parametrize(
    "outcome",
    [email_service.SENT, email_service.UNKNOWN, email_service.FAILED, email_service.NOT_CONFIGURED],
)
def test_new_brief_reports_email_outcome(monkeypatch, caplog, outcome):
    calls = _patch(monkeypatch, deliver=lambda: outcome)
    with caplog.at_level(logging.INFO, logger="services.digest_service"):
        r = _client().get("/api/digest", params={"date": "2026-11-16"})

    assert r.status_code == 200, r.text
    assert r.json()["emailed"] == outcome
    assert r.json()["reused"] is False
    assert calls["emails"] == [(42, "u@example.com")]

    sent_logs = [rec for rec in caplog.records if "Brief email sent" in rec.getMessage()]
    warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING and "Brief email" in rec.getMessage()]
    if outcome == email_service.SENT:
        assert sent_logs and not warnings
    else:
        assert not sent_logs, "a send that was not confirmed was logged as sent"
        assert warnings and outcome in warnings[0].getMessage()


def test_sender_crash_is_failed_and_brief_still_returned(monkeypatch, caplog):
    def _boom():
        raise RuntimeError("smtp down")

    calls = _patch(monkeypatch, deliver=_boom)
    with caplog.at_level(logging.INFO, logger="services.digest_service"):
        r = _client().get("/api/digest", params={"date": "2026-11-16"})

    assert r.status_code == 200, r.text
    assert r.json()["execution_id"] == 42
    assert r.json()["emailed"] == "failed"
    assert not [rec for rec in caplog.records if "Brief email sent" in rec.getMessage()]
    assert [rec for rec in caplog.records if rec.levelno == logging.WARNING]


def test_no_brief_outcome_is_reported_as_failed(monkeypatch):
    _patch(monkeypatch, deliver=lambda: email_service.NO_BRIEF)
    r = _client().get("/api/digest", params={"date": "2026-11-16"})
    assert r.status_code == 200, r.text
    assert r.json()["emailed"] == "failed"


def test_no_address_means_no_send_and_null(monkeypatch):
    calls = _patch(monkeypatch, deliver=lambda: email_service.SENT)
    r = _client(email=None).get("/api/digest", params={"date": "2026-11-16"})
    assert r.status_code == 200, r.text
    assert r.json()["emailed"] is None
    assert calls["emails"] == []


def test_reused_brief_sends_nothing_and_emailed_is_null(monkeypatch):
    calls = _patch(monkeypatch, deliver=lambda: email_service.SENT)
    existing = SimpleNamespace(
        execution_id=9,
        created_at="2026-11-16T08:00:00Z",
        narrative="Earlier brief.",
        what_to_watch="w",
        digest_date="2026-11-16",
        priority_tickers=[],
    )
    monkeypatch.setattr(digest_router, "find_reusable_brief", lambda *a, **kw: existing)
    monkeypatch.setattr(
        digest_router,
        "_brief_item_to_response",
        lambda b: digest_router.DigestBriefItem(
            execution_id=b.execution_id,
            created_at=b.created_at,
            narrative=b.narrative,
            what_to_watch=b.what_to_watch,
            digest_date=b.digest_date,
            priority_tickers=b.priority_tickers,
        ),
    )

    r = _client().get("/api/digest", params={"date": "2026-11-16"})

    assert r.status_code == 200, r.text
    assert r.json()["reused"] is True
    assert r.json()["emailed"] is None
    assert calls["emails"] == []
    assert calls["charges"] == []


def test_skill_md_says_a_new_brief_is_emailed():
    text = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
    assert "emailed" in text
    assert "not_configured" in text
