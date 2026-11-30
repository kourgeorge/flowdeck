"""Chat history shows the real charge (T-154).

A turn whose provider reported no usage is billed the reserved hold, but its saved
message had no total_tokens, so after a reload the history showed no charge at all.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import database
from auth import get_current_user
from database import Base
from models.db_models import ChatMessage, Usage, User
from routers import chat as chat_router
from services.chat_turn_service import ChatTurnService


class _FakeChatService:
    def __init__(self, tokens_used: Optional[int], llm_usage: Optional[dict]) -> None:
        self.tokens_used = tokens_used
        self.llm_usage = llm_usage

    def chat_stream(self, messages, user_id=None, db=None, context=None):
        yield f"data: {json.dumps({'type': 'token', 'content': 'Hi there'})}\n\n"
        done = {"type": "done", "tokens_used": self.tokens_used, "llm_usage": self.llm_usage}
        yield f"data: {json.dumps(done)}\n\n"


@pytest.fixture
def chat_db(monkeypatch):
    monkeypatch.setenv("CHAT_MAX_PLATFORM_TOKENS", "20")
    engine = create_engine("sqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SessionLocal = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add(User(id=1, email="chat@example.com", hashed_password="x", token_balance=500))
    db.commit()
    db.close()
    monkeypatch.setattr("services.chat_turn_service.SessionLocal", SessionLocal)
    yield SessionLocal
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture
def chat_client(chat_db):
    app = FastAPI()
    app.include_router(chat_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="chat@example.com")

    def _get_db():
        db = chat_db()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[database.get_db] = _get_db
    return TestClient(app)


def _run_turn(monkeypatch, tokens_used, llm_usage):
    service = ChatTurnService()
    try:
        turn_id, session_id, messages = service.prepare_turn(
            user_id=1, body_messages=[{"role": "user", "content": "How is NVDA doing?"}], session_id=None,
        )
        monkeypatch.setattr("services.chat_turn_service.get_chat_service",
            lambda: _FakeChatService(tokens_used, llm_usage))
        result = service.run_turn_sync(
            turn_id=turn_id, session_id=session_id, user_id=1, messages=messages, context=None,
        )
    finally:
        service._workers.shutdown(wait=True)
    assert result["type"] == "done", result
    return session_id


def _assistant_out(chat_client, session_id):
    r = chat_client.get(f"/api/chat/sessions/{session_id}")
    assert r.status_code == 200, r.text
    return [m for m in r.json()["messages"] if m["role"] == "assistant"][-1]


def test_hold_billed_turn_shows_the_hold_in_history(chat_db, chat_client, monkeypatch):
    session_id = _run_turn(monkeypatch, None, None)

    out = _assistant_out(chat_client, session_id)
    assert out["platform_tokens_used"] == 20
    assert out["tokens_used"] is None
    assert out["usage_estimated"] is True
    db = chat_db()
    try:
        assert db.query(Usage).filter_by(transaction_type="chat_cost").one().amount == -20
    finally:
        db.close()


def test_normal_turn_still_shows_real_usage(chat_db, chat_client, monkeypatch):
    usage = {"input_tokens": 40000, "output_tokens": 5000, "total_tokens": 45000}
    session_id = _run_turn(monkeypatch, 45000, usage)

    out = _assistant_out(chat_client, session_id)
    assert out["tokens_used"] == 45000
    assert out["platform_tokens_used"] == 5
    assert out["usage_estimated"] is False


def test_old_message_with_only_total_tokens_still_works():
    m = ChatMessage(role="assistant", content="old", sort_order=1,
        model_metadata_json=json.dumps({"total_tokens": 45000}))
    out = chat_router._message_to_out(m)
    assert out.tokens_used == 45000
    assert out.platform_tokens_used == 5
    assert out.usage_estimated is False
