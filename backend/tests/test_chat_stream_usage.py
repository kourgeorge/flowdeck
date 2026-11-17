"""Chat billing from streamed usage (T-150).

Streamed turns used to never ask the provider for usage, so a ~45k-token turn was
billed `1 + tools_called` LLM tokens = 1 platform token. These tests drive the real
agent stream with a fake model and settle the turn through ChatTurnService.
"""

from __future__ import annotations

import json
from typing import Iterator, Optional

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ai_engine.llm_provider import get_llm
from database import Base
from models.db_models import ChatReservation, Usage, User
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
        assert result["tokens_used"] == 0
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
