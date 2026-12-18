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
