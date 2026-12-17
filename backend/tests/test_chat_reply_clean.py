"""POST /api/chat returns a clean reply plus charts (T-545).

The turn used to save and return the raw streamed tokens, so API users got the
CHART_JSON:{...} and FOLLOW_UP_JSON:[...] marker lines inside the reply and no
charts at all, though the system prompt and SKILL.md promise a clean reply.
"""

from __future__ import annotations

import json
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
from models.db_models import ChatMessage, User
from routers import chat as chat_router
from services.chat_service import ChatService

SPEC = {"title": "NVDA (1Y)", "type": "line", "xKey": "date", "yKeys": ["NVDA"],
        "data": [{"date": "2026-01", "NVDA": 120}]}
FOLLOW_UPS = ["Compare with AMD", "Show recent news"]


class _FakeAgent:
    """Streams the reply in chunks the way the real agent does: the chart line ends
    with a newline, the follow-up line is the reply's last line with none."""

    def stream(self, messages, **kwargs):
        chunks = [
            "NVDA is up strongly this year.\n",
            "CHART_JSON:" + json.dumps(SPEC) + "\n",
            "Margins remain high.\n",
            "FOLLOW_UP_JSON:" + json.dumps(FOLLOW_UPS),
        ]
        for chunk in chunks:
            yield f"data: {json.dumps({'type': 'token', 'content': chunk})}\n\n"
        usage = {"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000}
        yield f"data: {json.dumps({'type': 'done', 'tokens_used': 1000, 'tools_called': 0, 'llm_usage': usage})}\n\n"


@pytest.fixture
def chat_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SessionLocal = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add(User(id=1, email="chat@example.com", hashed_password="x", token_balance=500))
    db.commit()
    db.close()
    monkeypatch.setattr("services.chat_turn_service.SessionLocal", SessionLocal)
    monkeypatch.setattr("services.chat_service._build_system_prompt", lambda *a, **k: "sys")
    service = ChatService()
    service._agent = _FakeAgent()
    monkeypatch.setattr("services.chat_turn_service.get_chat_service", lambda: service)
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


def test_post_chat_reply_is_clean_and_carries_charts(chat_db, chat_client):
    r = chat_client.post("/api/chat", json={"messages": [{"role": "user", "content": "How is NVDA?"}]})
    assert r.status_code == 200, r.text
    body = r.json()

    assert "CHART_JSON" not in body["reply"]
    assert "FOLLOW_UP_JSON" not in body["reply"]
    assert "NVDA is up strongly this year." in body["reply"]
    assert "Margins remain high." in body["reply"]
    assert body["charts"] == [SPEC]
    assert body["follow_up_questions"] == FOLLOW_UPS

    db = chat_db()
    try:
        saved = db.query(ChatMessage).filter_by(role="assistant").one()
        assert "CHART_JSON" not in saved.content
        assert "FOLLOW_UP_JSON" not in saved.content
        assert saved.content == body["reply"]
    finally:
        db.close()

    h = chat_client.get(f"/api/chat/sessions/{body['session_id']}")
    assert h.status_code == 200, h.text
    out = [m for m in h.json()["messages"] if m["role"] == "assistant"][-1]
    assert out["content"] == body["reply"]
    assert out["charts"] == [SPEC]
    assert out["follow_up_questions"] == FOLLOW_UPS


def test_reply_without_markers_is_unchanged(chat_db, chat_client, monkeypatch):
    class _PlainAgent:
        def stream(self, messages, **kwargs):
            yield f"data: {json.dumps({'type': 'token', 'content': 'Just text.'})}\n\n"
            yield 'data: {"type":"done","tokens_used":1000,"tools_called":0}\n\n'

    service = ChatService()
    service._agent = _PlainAgent()
    monkeypatch.setattr("services.chat_turn_service.get_chat_service", lambda: service)

    r = chat_client.post("/api/chat", json={"messages": [{"role": "user", "content": "Hi"}]})
    assert r.status_code == 200, r.text
    assert r.json()["reply"] == "Just text."
    assert r.json()["charts"] is None


@pytest.mark.parametrize("reply", [
    # Two code blocks with one blank line between them must stay two blocks.
    "Here:\n```python\nx=1\n```\n\n```js\ny=2\n```\nend",
    # An empty code block the model wrote on purpose stays.
    "Example:\n```\n\n```\nok",
    # Extra blank lines with no marker are left alone.
    "a\n\n\n\nb\n",
])
def test_clean_reply_leaves_marker_free_text_alone(reply):
    from services.chat_turn_service import _clean_reply

    assert _clean_reply(reply) == reply


def test_clean_reply_removes_only_marker_lines():
    from services.chat_turn_service import _clean_reply

    reply = (
        "Intro\n```python\nx=1\n```\n\n```js\ny=2\n```\n\n"
        "```json\nCHART_JSON:{\"type\":\"line\"}\n```\n\n"
        "Outro\n\nFOLLOW_UP_JSON:[\"Next?\"]\n"
    )
    assert _clean_reply(reply) == (
        "Intro\n```python\nx=1\n```\n\n```js\ny=2\n```\n\nOutro"
    )
