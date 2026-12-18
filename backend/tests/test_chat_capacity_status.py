"""POST /api/chat with every chat slot busy answers 503 + Retry-After (T-580).

A 500 tells callers the server is broken and not to retry; a full set of chat
slots clears in seconds, so it must read as "try again later", like a full
analysis queue. Failing to start a worker is still a real failure (500).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import database
from auth import get_current_user
from routers import chat as chat_router
from services.chat_turn_service import CAPACITY_FULL_MESSAGE, UNABLE_TO_START_MESSAGE


class _FakeTurnService:
    def __init__(self, error_message):
        self.error_message = error_message

    def prepare_turn(self, *, user_id, body_messages, session_id):
        return 3, 7, body_messages

    def run_turn_sync(self, *, turn_id, session_id, user_id, messages, context):
        return {"type": "error", "turn_id": turn_id, "content": self.error_message}


def _client(monkeypatch, error_message):
    monkeypatch.setattr(chat_router, "get_chat_turn_service", lambda: _FakeTurnService(error_message))
    monkeypatch.setattr(chat_router.token_service, "get_balance", lambda user_id, db: 500)
    app = FastAPI()
    app.include_router(chat_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="chat@example.com")
    app.dependency_overrides[database.get_db] = lambda: None
    return TestClient(app)


BODY = {"messages": [{"role": "user", "content": "What about NVDA?"}]}


def test_capacity_full_is_503_with_retry_after(monkeypatch):
    r = _client(monkeypatch, CAPACITY_FULL_MESSAGE).post("/api/chat", json=BODY)

    assert r.status_code == 503
    assert r.json()["detail"] == CAPACITY_FULL_MESSAGE
    assert r.headers["Retry-After"] == str(chat_router.CHAT_CAPACITY_RETRY_AFTER_SECONDS)
    assert chat_router.CHAT_CAPACITY_RETRY_AFTER_SECONDS == 15


@pytest.mark.parametrize("message", [UNABLE_TO_START_MESSAGE, "Sorry, something went wrong"])
def test_unable_to_start_and_other_failures_stay_500(monkeypatch, message):
    r = _client(monkeypatch, message).post("/api/chat", json=BODY)

    assert r.status_code == 500
    assert "Retry-After" not in r.headers


def _real_stream_setup(monkeypatch):
    # Real ChatTurnService on an in-memory DB, so the test sees what a refusal
    # really deletes (T-581) rather than what a fake claims.
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from models.db_models import User
    from services import chat_turn_service as chat_turn_module
    from services import token_service

    engine = create_engine("sqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SessionLocal = sessionmaker(bind=engine)
    database.Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        db.add(User(id=1, email="chat@example.com", hashed_password="x", token_balance=0))
        db.commit()
        assert token_service.record_transaction(1, 100, "initial_balance", db) is not None
    monkeypatch.setattr(chat_turn_module, "SessionLocal", SessionLocal)
    monkeypatch.setattr(chat_turn_module, "get_chat_service",
        lambda: pytest.fail("a refused turn must not call the provider"))

    service = chat_turn_module.ChatTurnService()
    monkeypatch.setattr(chat_router, "get_chat_turn_service", lambda: service)

    app = FastAPI()
    app.include_router(chat_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="chat@example.com")

    def _get_db():
        with SessionLocal() as db:
            yield db

    app.dependency_overrides[database.get_db] = _get_db
    return service, SessionLocal, engine, TestClient(app)


def _assert_nothing_left(service, SessionLocal):
    from models.db_models import ChatMessage, ChatSession, ChatTurn
    from services import token_service

    with SessionLocal() as db:
        assert db.query(ChatTurn).count() == 0
        assert db.query(ChatSession).count() == 0
        assert db.query(ChatMessage).count() == 0
        assert token_service.get_balance(1, db) == 100
    assert service._subscribers == {}


def test_stream_capacity_full_is_503_with_retry_after(monkeypatch):
    # The capacity refusal deletes the turn and the session it created, so
    # the stream must not answer 200 with a "started" event naming those ids.
    service, SessionLocal, engine, client = _real_stream_setup(monkeypatch)
    while service._slots.acquire(blocking=False):
        pass
    try:
        r = client.post("/api/chat/stream", json=BODY)
    finally:
        service._workers.shutdown(wait=True)

    assert r.status_code == 503
    assert r.json()["detail"] == CAPACITY_FULL_MESSAGE
    assert r.headers["Retry-After"] == "15"
    _assert_nothing_left(service, SessionLocal)
    engine.dispose()


def test_stream_unable_to_start_is_500_before_the_stream(monkeypatch):
    # A worker pool shut down mid-redeploy refuses the job; that refusal also
    # deletes the turn and its new session, so the stream must answer 500
    # (like POST /api/chat) instead of a 200 "started" with ids that 404.
    service, SessionLocal, engine, client = _real_stream_setup(monkeypatch)
    service._workers.shutdown(wait=True)
    r = client.post("/api/chat/stream", json=BODY)

    assert r.status_code == 500
    assert r.json()["detail"] == UNABLE_TO_START_MESSAGE
    assert "Retry-After" not in r.headers
    _assert_nothing_left(service, SessionLocal)
    engine.dispose()
