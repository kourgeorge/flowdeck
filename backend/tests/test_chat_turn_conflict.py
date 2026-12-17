"""A chat session runs one turn at a time (T-538).

A second turn on a session whose turn is still running gets 409 on both chat
routes, before anything is reserved, and deleting such a session gets 409 and
leaves it in place. Agents only learn this from the docs, so the public
OpenAPI schema must list 409 on all three routes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import database
from auth import get_current_user
from database import Base
from models.db_models import ChatSession, ChatTurn, Usage, User
from routers import chat as chat_router
from services import token_service
from services.chat_turn_service import ChatTurnService

TURN_CONFLICT = "A turn is already running in this session"
DELETE_CONFLICT = "Wait for the running turn to finish before deleting this session"


@pytest.fixture
def chat_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SessionLocal = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add(User(id=1, email="chat@example.com", hashed_password="x", token_balance=500))
    db.add(ChatSession(id=7, user_id=1))
    db.add(ChatTurn(id=3, session_id=7, user_id=1, status="running"))
    db.commit()
    token_service.ensure_user_balance(1, db)
    db.commit()
    db.close()
    monkeypatch.setattr("services.chat_turn_service.SessionLocal", SessionLocal)
    yield SessionLocal
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture
def chat_client(chat_db, monkeypatch):
    service = ChatTurnService()
    # Turn 3 stands for one a worker in this process is still running; a
    # "running" row with no live worker is dead and gets cleared (T-567).
    service._live_turns.add(3)
    monkeypatch.setattr(chat_router, "get_chat_turn_service", lambda: service)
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
    yield TestClient(app)
    service._workers.shutdown(wait=True)


def _ledger(chat_db):
    db = chat_db()
    try:
        rows = [(u.transaction_type, u.amount) for u in db.query(Usage).order_by(Usage.id)]
        return rows, token_service.get_balance(1, db)
    finally:
        db.close()


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
def test_second_turn_gets_409_and_nothing_is_charged(chat_db, chat_client, path):
    before = _ledger(chat_db)
    body = {"messages": [{"role": "user", "content": "And AMD?"}], "session_id": 7}

    r = chat_client.post(path, json=body)

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == TURN_CONFLICT
    assert _ledger(chat_db) == before
    db = chat_db()
    try:
        assert db.query(ChatTurn).filter_by(session_id=7).count() == 1
    finally:
        db.close()


def test_deleting_a_session_with_a_running_turn_gets_409_and_keeps_it(chat_db, chat_client):
    r = chat_client.delete("/api/chat/sessions/7")

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == DELETE_CONFLICT
    db = chat_db()
    try:
        assert db.get(ChatSession, 7) is not None
    finally:
        db.close()


def test_public_schema_lists_409_on_the_three_chat_routes():
    import main

    paths = main.app.openapi()["paths"]
    for path, method, detail in [
        ("/api/chat", "post", TURN_CONFLICT),
        ("/api/chat/stream", "post", TURN_CONFLICT),
        ("/api/chat/sessions/{session_id}", "delete", DELETE_CONFLICT),
    ]:
        op = paths[path][method]
        assert "409" in op["responses"], (path, method)
        assert detail in str(op["responses"]["409"]), (path, method)
        assert "409" in op["description"], (path, method)
