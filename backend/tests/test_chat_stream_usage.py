"""Chat billing from streamed usage (T-150).

Streamed turns used to never ask the provider for usage, so a ~45k-token turn was
billed `1 + tools_called` LLM tokens = 1 platform token. These tests drive the real
agent stream with a fake model and settle the turn through ChatTurnService.
"""

from __future__ import annotations

import json
from typing import Iterator, Optional

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ai_engine.llm_provider import get_llm
import database
from auth import get_current_user
from database import Base
from models.db_models import ChatReservation, Usage, User
from routers import chat as chat_router
from services.chat_turn_service import ChatTurnService


class _FakeStreamLLM(BaseChatModel):
    """Streams a short reply; sends a final usage chunk only when `usage` is set,
    like an OpenAI-style server that reports usage only when asked."""

    usage: Optional[dict] = None
    model_name: str = "gpt-4o"

    @property
    def _llm_type(self) -> str:
        return "fake-stream"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="Hi there"))])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs) -> Iterator[ChatGenerationChunk]:
        for piece in ("Hi", " there"):
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))
        if self.usage:
            yield ChatGenerationChunk(message=AIMessageChunk(content="", usage_metadata=self.usage))


class _AgentChatService:
    def __init__(self, usage: Optional[dict]) -> None:
        self.usage = usage

    def chat_stream(self, messages, user_id=None, db=None, context=None):
        from ai_engine.agent.graph import FlowDeckAgent

        agent = FlowDeckAgent(_FakeStreamLLM(usage=self.usage))
        yield from agent.stream(messages, user_id=user_id, db=None)


class _AgentRunChatService:
    """Drives the non-streaming FlowDeckAgent.run() and hands its result to the turn
    service as a done event, so billing sees exactly what run() reported."""

    def chat_stream(self, messages, user_id=None, db=None, context=None):
        from ai_engine.agent.graph import FlowDeckAgent

        result = FlowDeckAgent(_FakeStreamLLM(usage=None)).run(messages, user_id=user_id, db=None)
        self.run_result = result
        yield f"data: {json.dumps({'type': 'token', 'content': result['reply']})}\n\n"
        done = {"type": "done", **{k: v for k, v in result.items() if k != "reply"}}
        yield f"data: {json.dumps(done)}\n\n"


@pytest.fixture(autouse=True)
def _no_tools(monkeypatch):
    monkeypatch.setattr("ai_engine.agent.lc_tools.get_all_lc_tools", lambda **kwargs: [])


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
    yield SessionLocal
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def _run_turn(monkeypatch, usage: Optional[dict]):
    service = ChatTurnService()
    try:
        turn_id, session_id, messages = service.prepare_turn(
            user_id=1, body_messages=[{"role": "user", "content": "How is NVDA doing?"}], session_id=None,
        )
        monkeypatch.setattr("services.chat_turn_service.get_chat_service", lambda: _AgentChatService(usage))
        result = service.run_turn_sync(
            turn_id=turn_id, session_id=session_id, user_id=1, messages=messages, context=None,
        )
    finally:
        service._workers.shutdown(wait=True)
    return turn_id, result


def test_get_llm_asks_openai_style_providers_for_stream_usage(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    for provider in ("openai", "ollama", "openrouter"):
        llm = get_llm("chat", {"llm_provider": provider})
        assert llm.stream_usage is True, provider
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test")
    assert get_llm("chat", {"llm_provider": "azure"}).stream_usage is True


def test_stream_with_usage_chunk_bills_by_the_documented_rule(chat_db, monkeypatch):
    usage = {"input_tokens": 40000, "output_tokens": 5000, "total_tokens": 45000}
    turn_id, result = _run_turn(monkeypatch, usage)

    assert result["type"] == "done", result
    assert result["tokens_used"] == 45000
    # 10,000 LLM tokens per platform token, rounded up (api_docs: 48,213 -> 5).
    assert result["platform_tokens_used"] == 5
    assert result["usage_estimated"] is False
    db = chat_db()
    try:
        cost = db.query(Usage).filter_by(transaction_type="chat_cost").one()
        assert cost.amount == -5
        assert cost.llm_tokens == 45000
    finally:
        db.close()


def test_stream_without_usage_bills_the_reserved_hold_as_estimated(chat_db, monkeypatch, caplog):
    with caplog.at_level("WARNING"):
        turn_id, result = _run_turn(monkeypatch, None)

    assert result["type"] == "done", result
    db = chat_db()
    try:
        hold = db.get(ChatReservation, turn_id).amount
        assert hold > 1  # otherwise this test could not tell the hold from the old guess
        assert result["platform_tokens_used"] == hold
        assert result["usage_estimated"] is True
        assert result["tokens_used"] is None
        cost = db.query(Usage).filter_by(transaction_type="chat_cost").one()
        assert cost.amount == -hold
        assert cost.llm_tokens is None
        meta = json.loads(cost.metadata_json)
        assert meta["estimated"] is True
        assert "cost_usd" not in meta
        # Hold and release net to zero, so the user paid exactly the hold.
        total = sum(u.amount for u in db.query(Usage).filter(Usage.user_id == 1).all()
                    if u.transaction_type in ("chat_reserve", "chat_release", "chat_cost"))
        assert total == -hold
    finally:
        db.close()
    assert any("no LLM usage" in r.getMessage() or "reserved hold" in r.getMessage() for r in caplog.records)


def _hold_and_cost(SessionLocal, turn_id):
    db = SessionLocal()
    try:
        hold = db.get(ChatReservation, turn_id).amount
        cost = db.query(Usage).filter_by(transaction_type="chat_cost").one()
        return hold, cost.amount, cost.llm_tokens
    finally:
        db.close()


def test_non_streaming_run_without_usage_reports_no_count_and_bills_the_hold(chat_db, monkeypatch):
    fake = _AgentRunChatService()
    service = ChatTurnService()
    try:
        turn_id, session_id, messages = service.prepare_turn(
            user_id=1, body_messages=[{"role": "user", "content": "How is NVDA doing?"}], session_id=None,
        )
        monkeypatch.setattr("services.chat_turn_service.get_chat_service", lambda: fake)
        result = service.run_turn_sync(
            turn_id=turn_id, session_id=session_id, user_id=1, messages=messages, context=None,
        )
    finally:
        service._workers.shutdown(wait=True)

    # run() itself no longer invents 1 + tools_called.
    assert fake.run_result["tokens_used"] is None
    assert fake.run_result["usage_estimated"] is True
    assert result["type"] == "done", result
    hold, cost, llm_tokens = _hold_and_cost(chat_db, turn_id)
    assert hold > 1
    assert cost == -hold
    assert llm_tokens is None
    assert result["platform_tokens_used"] == hold
    assert result["tokens_used"] is None


def test_sync_chat_route_returns_null_tokens_used_when_no_usage_arrives(chat_db, monkeypatch):
    service = ChatTurnService()
    monkeypatch.setattr("routers.chat.get_chat_turn_service", lambda: service)
    monkeypatch.setattr("services.chat_turn_service.get_chat_service", lambda: _AgentChatService(None))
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
    try:
        r = TestClient(app).post("/api/chat", json={"messages": [{"role": "user", "content": "How is NVDA doing?"}]})
    finally:
        service._workers.shutdown(wait=True)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tokens_used"] is None
    assert body["usage_estimated"] is True
    hold, cost, _ = _hold_and_cost(chat_db, body["turn_id"])
    assert body["platform_tokens_used"] == hold
    assert cost == -hold
