"""POST /api/digest/briefs/{id}/send-email: each delivery outcome gets its own
answer, and sends are limited per user.

Every failed send used to come back as 503 "Digest email service unavailable",
including an SMTP timeout after the mail server may already have taken the
message. Users pressed the button again and got the brief twice, and nothing
stopped a loop from using up the email quota shared with other emails.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database
from auth import get_current_user
from database import Base
from models.db_models import Execution, Report, User
from routers import digest as digest_router
from services import email_delivery, email_service
from services.email_service import FAILED, NO_BRIEF, NOT_CONFIGURED, SENT, UNKNOWN

A, B = 1, 2


@pytest.fixture
def brief_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SessionLocal = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add(User(id=A, email="a@example.com", hashed_password="x", token_balance=500))
    db.add(User(id=B, email="b@example.com", hashed_password="x", token_balance=500))
    db.commit()
    db.close()
    monkeypatch.setattr(email_service, "SessionLocal", SessionLocal)
    digest_router.reset_send_email_rate_limit()
    clock = {"now": 1000.0}
    monkeypatch.setattr(digest_router, "_clock", lambda: clock["now"])
    yield SimpleNamespace(SessionLocal=SessionLocal, clock=clock)
    digest_router.reset_send_email_rate_limit()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def _add_brief(SessionLocal, user_id: int, with_report: bool = True) -> int:
    db = SessionLocal()
    try:
        ex = Execution(execution_type="daily_digest", subject_type="user_date",
                       subject_id=f"{user_id}:2026-12-16", creator_id=user_id, status="completed")
        db.add(ex)
        db.flush()
        if with_report:
            db.add(Report(execution_id=ex.id, report_type="daily_digest",
                          content="Markets were calm.",
                          metadata_json='{"digest_date": "2026-12-16", "span_label": "Daily"}'))
        db.commit()
        return ex.id
    finally:
        db.close()


def _client_as(SessionLocal, user_id: int) -> TestClient:
    app = FastAPI()
    app.include_router(digest_router.router)
    user = SimpleNamespace(id=user_id, email=f"{'a' if user_id == A else 'b'}@example.com")
    app.dependency_overrides[get_current_user] = lambda: user

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[database.get_db] = _get_db
    return TestClient(app)


def _fake_sender(monkeypatch, outcome: str) -> list:
    calls: list = []

    def _send(execution_id, email):
        calls.append((execution_id, email))
        return outcome

    monkeypatch.setattr(digest_router, "deliver_daily_digest_email_to_user", _send)
    return calls


# --- Route: one answer per outcome -------------------------------------------

def test_sent_returns_204(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    calls = _fake_sender(monkeypatch, SENT)
    r = _client_as(brief_db.SessionLocal, A).post(f"/api/digest/briefs/{brief}/send-email")
    assert r.status_code == 204, r.text
    assert calls == [(brief, "a@example.com")]


def test_unknown_returns_202_and_asks_not_to_resend(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _fake_sender(monkeypatch, UNKNOWN)
    r = _client_as(brief_db.SessionLocal, A).post(f"/api/digest/briefs/{brief}/send-email")
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == UNKNOWN
    assert body["message"] == "Your brief may have been sent. Please don't resend it."


def test_no_brief_returns_404(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _fake_sender(monkeypatch, NO_BRIEF)
    r = _client_as(brief_db.SessionLocal, A).post(f"/api/digest/briefs/{brief}/send-email")
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "Brief not found"


def test_not_configured_returns_503_email_not_set_up(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _fake_sender(monkeypatch, NOT_CONFIGURED)
    r = _client_as(brief_db.SessionLocal, A).post(f"/api/digest/briefs/{brief}/send-email")
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == "Email is not set up"
    assert "retry-after" not in r.headers


def test_failed_returns_503_with_retry_after(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _fake_sender(monkeypatch, FAILED)
    r = _client_as(brief_db.SessionLocal, A).post(f"/api/digest/briefs/{brief}/send-email")
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == "We couldn't send your brief. Please try again in a minute."
    assert int(r.headers["retry-after"]) > 0


def test_someone_elses_brief_is_404_without_sending(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    calls = _fake_sender(monkeypatch, SENT)
    r = _client_as(brief_db.SessionLocal, B).post(f"/api/digest/briefs/{brief}/send-email")
    assert r.status_code == 404, r.text
    assert calls == []


# --- Route: per-user limit -----------------------------------------------------

def _post_n(client, brief, n):
    return [client.post(f"/api/digest/briefs/{brief}/send-email").status_code for _ in range(n)]


def test_sixth_send_in_ten_minutes_is_429_without_calling_sender(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    calls = _fake_sender(monkeypatch, SENT)
    client = _client_as(brief_db.SessionLocal, A)
    assert _post_n(client, brief, 5) == [204] * 5
    r = client.post(f"/api/digest/briefs/{brief}/send-email")
    assert r.status_code == 429, r.text
    assert r.json()["detail"] == digest_router.SEND_EMAIL_RATE_LIMITED_MESSAGE
    assert 0 < int(r.headers["retry-after"]) <= 600
    assert len(calls) == 5


def test_unknown_counts_toward_the_limit(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    calls = _fake_sender(monkeypatch, UNKNOWN)
    client = _client_as(brief_db.SessionLocal, A)
    assert _post_n(client, brief, 6) == [202] * 5 + [429]
    assert len(calls) == 5


def test_another_user_is_not_blocked(brief_db, monkeypatch):
    a_brief = _add_brief(brief_db.SessionLocal, A)
    b_brief = _add_brief(brief_db.SessionLocal, B)
    _fake_sender(monkeypatch, SENT)
    a = _client_as(brief_db.SessionLocal, A)
    assert _post_n(a, a_brief, 6)[-1] == 429
    b = _client_as(brief_db.SessionLocal, B)
    assert b.post(f"/api/digest/briefs/{b_brief}/send-email").status_code == 204


def test_sends_allowed_again_after_the_window(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _fake_sender(monkeypatch, SENT)
    client = _client_as(brief_db.SessionLocal, A)
    assert _post_n(client, brief, 6)[-1] == 429
    brief_db.clock["now"] += 601
    assert client.post(f"/api/digest/briefs/{brief}/send-email").status_code == 204


@pytest.mark.parametrize("outcome", [FAILED, NOT_CONFIGURED, NO_BRIEF])
def test_unsent_outcomes_do_not_use_the_limit(brief_db, monkeypatch, outcome):
    brief = _add_brief(brief_db.SessionLocal, A)
    _fake_sender(monkeypatch, outcome)
    client = _client_as(brief_db.SessionLocal, A)
    _post_n(client, brief, 6)
    calls = _fake_sender(monkeypatch, SENT)
    assert _post_n(client, brief, 5) == [204] * 5
    assert len(calls) == 5


def test_not_found_does_not_use_the_limit(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _fake_sender(monkeypatch, SENT)
    client = _client_as(brief_db.SessionLocal, A)
    assert _post_n(client, 999_999, 6) == [404] * 6
    assert _post_n(client, brief, 5) == [204] * 5


def test_sender_crash_does_not_use_the_limit(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)

    def _boom(execution_id, email):
        raise RuntimeError("smtp exploded")

    monkeypatch.setattr(digest_router, "deliver_daily_digest_email_to_user", _boom)
    client = _client_as(brief_db.SessionLocal, A)
    r = client.post(f"/api/digest/briefs/{brief}/send-email")
    assert r.status_code == 503, r.text
    _fake_sender(monkeypatch, SENT)
    assert _post_n(client, brief, 5) == [204] * 5


# --- email_service.deliver_daily_digest_email_to_user ----------------------------

def _transports(monkeypatch, smtp=None, api=None):
    """Fake SMTP and API senders; each returns the given outcome for everyone."""
    used = {"smtp": [], "api": []}
    monkeypatch.setattr(email_delivery, "_get_smtp_password", lambda: "pw" if smtp else None)
    monkeypatch.setattr(email_delivery, "_get_api_key", lambda: "key" if api else None)

    def _smtp(to, *args, **kwargs):
        used["smtp"].append(list(to))
        return {e: smtp for e in to}

    def _api(to, *args, **kwargs):
        used["api"].append(list(to))
        return {e: api for e in to}

    monkeypatch.setattr(email_delivery, "_smtp_send_each", _smtp)
    monkeypatch.setattr(email_delivery, "_api_send_each", _api)
    from services import share_service
    monkeypatch.setattr(share_service, "get_share_url", lambda execution_id: None)
    return used


def test_service_sent(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _transports(monkeypatch, smtp=SENT)
    assert email_service.deliver_daily_digest_email_to_user(brief, "a@example.com") == SENT
    assert email_service.send_daily_digest_email_to_user(brief, "a@example.com") is True


def test_service_smtp_timeout_is_unknown_and_not_retried_via_api(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    used = _transports(monkeypatch, smtp=UNKNOWN, api=SENT)
    assert email_service.deliver_daily_digest_email_to_user(brief, "a@example.com") == UNKNOWN
    assert used["api"] == []
    # The scheduler only counts confirmed sends as success.
    assert email_service.send_daily_digest_email_to_user(brief, "a@example.com") is False


def test_service_smtp_failure_falls_back_to_api(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    used = _transports(monkeypatch, smtp=FAILED, api=SENT)
    assert email_service.deliver_daily_digest_email_to_user(brief, "a@example.com") == SENT
    assert used["api"] == [["a@example.com"]]


def test_service_failed(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _transports(monkeypatch, smtp=FAILED, api=FAILED)
    assert email_service.deliver_daily_digest_email_to_user(brief, "a@example.com") == FAILED
    assert email_service.send_daily_digest_email_to_user(brief, "a@example.com") is False


def test_service_brief_without_report_is_no_brief(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A, with_report=False)
    used = _transports(monkeypatch, smtp=SENT)
    assert email_service.deliver_daily_digest_email_to_user(brief, "a@example.com") == NO_BRIEF
    assert email_service.deliver_daily_digest_email_to_user(999_999, "a@example.com") == NO_BRIEF
    assert used["smtp"] == []


def test_service_no_transport_is_not_configured(brief_db, monkeypatch):
    brief = _add_brief(brief_db.SessionLocal, A)
    _transports(monkeypatch)
    assert email_service.deliver_daily_digest_email_to_user(brief, "a@example.com") == NOT_CONFIGURED


@pytest.mark.parametrize("email", ["", "not-an-email", None])
def test_service_unusable_email_is_not_configured(brief_db, monkeypatch, email):
    brief = _add_brief(brief_db.SessionLocal, A)
    used = _transports(monkeypatch, smtp=SENT)
    assert email_service.deliver_daily_digest_email_to_user(brief, email) == NOT_CONFIGURED
    assert used["smtp"] == []
