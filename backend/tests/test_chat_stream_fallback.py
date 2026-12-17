"""Chat stream fallback must not send the answer twice (T-525).

When a stream broke partway, _invoke_llm_with_streaming called the model again and
sent the whole new answer as another token event. The browser already showed the
streamed start and the done event does not replace it, so the user saw
"Apple beat Apple beat estimates.". The fallback is now kept only when nothing was
sent yet; otherwise the turn fails through the normal failed-turn path.
"""

from __future__ import annotations

import json
from typing import Iterator, List

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from models.db_models import ChatReservation, ChatTurn, Usage, User
from services.chat_turn_service import ChatTurnService

ANSWER = "Apple beat estimates."


class _BrokenStreamLLM(BaseChatModel):
    """Streams `pieces`, then raises. invoke() returns the full answer. (Other
    helpers such as follow-up questions also call invoke(), so the tests check
    what reached the client rather than counting calls.)"""

    pieces: List[str] = []

    @property
    def _llm_type(self) -> str:
        return "fake-broken-stream"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=ANSWER))])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs) -> Iterator[ChatGenerationChunk]:
        for piece in self.pieces:
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))
        raise ConnectionError("stream dropped")


class _RecordingChatService:
    def __init__(self, llm: _BrokenStreamLLM, sent: list) -> None:
        self.llm = llm
        self.sent = sent

    def chat_stream(self, messages, user_id=None, db=None, context=None):
        from ai_engine.agent.graph import FlowDeckAgent

        agent = FlowDeckAgent(self.llm)
        for event in agent.stream(messages, user_id=user_id, db=None):
            self.sent.append(event)
            yield event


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


def _run_turn(monkeypatch, llm):
    sent: list = []
    service = ChatTurnService()
    try:
        turn_id, session_id, messages = service.prepare_turn(
            user_id=1, body_messages=[{"role": "user", "content": "Did Apple beat?"}], session_id=None,
        )
        monkeypatch.setattr("services.chat_turn_service.get_chat_service",
                            lambda: _RecordingChatService(llm, sent))
        result = service.run_turn_sync(
            turn_id=turn_id, session_id=session_id, user_id=1, messages=messages, context=None,
        )
    finally:
        service._workers.shutdown(wait=True)
    events = [json.loads(e[len("data: "):]) for e in sent if e.startswith("data: ")]
    tokens = "".join(e["content"] for e in events if e.get("type") == "token")
    return turn_id, result, tokens


def test_stream_that_fails_before_any_text_falls_back_and_sends_answer_once(chat_db, monkeypatch):
    llm = _BrokenStreamLLM(pieces=[])
    turn_id, result, tokens = _run_turn(monkeypatch, llm)

    assert result["type"] == "done", result
    assert tokens == ANSWER
    assert result["content"] == ANSWER


def test_stream_that_fails_after_text_fails_the_turn_without_a_second_answer(chat_db, monkeypatch):
    llm = _BrokenStreamLLM(pieces=["Apple ", "beat "])
    turn_id, result, tokens = _run_turn(monkeypatch, llm)

    assert tokens == "Apple beat "
    assert result["type"] == "error", result
    db = chat_db()
    try:
        assert db.get(ChatTurn, turn_id).status == "failed"
        reservation = db.get(ChatReservation, turn_id)
        assert reservation.settled is True
        kinds = [u.transaction_type for u in db.query(Usage).filter(Usage.user_id == 1).all()]
        assert "chat_release" in kinds
        assert "chat_cost" not in kinds
        assert db.get(User, 1).token_balance == 500
    finally:
        db.close()
