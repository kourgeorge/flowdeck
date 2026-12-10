"""A failed chat turn must not show users raw exception text.

Exception text from the info service and LLM providers names internal hosts
and ports. Users get a fixed message; ChatTurn.error_message keeps the raw text
for admins and the log has the full exception.
"""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from models.db_models import ChatTurn, User
from services import token_service

RAW = ("HTTPConnectionPool(host='info-service.internal', port=8000): "
       "Max retries exceeded")
SAFE = "Sorry, something went wrong answering that. Please try again."


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    # Same setup as test_critical_high_regressions.runtime.
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, 'SessionLocal', sessions)
    from services import report_service, chat_turn_service, data_cache
    monkeypatch.setattr(report_service, 'SessionLocal', sessions)
    monkeypatch.setattr(chat_turn_service, 'SessionLocal', sessions)
    monkeypatch.setattr(data_cache, '_store', data_cache._SQLiteTTLStore(str(tmp_path / 'cache.sqlite'), 128))
    with sessions() as db:
        db.add_all([User(id=1, email='first@example.invalid')])
        db.commit()
    yield SimpleNamespace(engine=engine, sessions=sessions)
    engine.dispose()


def _run_turn_with(runtime, monkeypatch, chat_stream):
    from services import chat_turn_service
    monkeypatch.setattr(chat_turn_service, 'get_chat_service',
                        lambda: SimpleNamespace(chat_stream=chat_stream))
    service = chat_turn_service.ChatTurnService()
    turn_id, session_id, history = service.prepare_turn(
        user_id=1, session_id=None, body_messages=[{'role': 'user', 'content': 'hello'}])
    published = []
    monkeypatch.setattr(service, '_publish', lambda _tid, payload: published.append(payload))
    result = service._execute_turn(turn_id=turn_id, session_id=session_id, user_id=1,
                                   messages=history, context=None, publish_events=True)
    service._workers.shutdown(wait=True)
    return service, turn_id, result, published


def _assert_safe(text):
    assert text == SAFE
    assert 'internal' not in text and 'HTTPConnectionPool' not in text


def test_raising_chat_service_is_hidden_from_user_but_kept_for_admins(runtime, monkeypatch):
    from services.chat_turn_service import get_turn_for_user, turn_to_payload

    def chat_stream(*_args, **_kwargs):
        raise ConnectionError(RAW)
        yield  # pragma: no cover - makes this a generator

    _, turn_id, result, published = _run_turn_with(runtime, monkeypatch, chat_stream)
    assert result['type'] == 'error'
    _assert_safe(result['content'])
    errors = [p for p in published if p and p.get('type') == 'error']
    assert len(errors) == 1
    _assert_safe(errors[0]['content'])
    assert not any(RAW in json.dumps(p) for p in published if p)
    with runtime.sessions() as db:
        turn = get_turn_for_user(db, turn_id, 1)
        assert turn.status == 'failed'
        assert turn.error_message == RAW
        _assert_safe(turn_to_payload(turn)['error_message'])
        # Reserved tokens still come back on failure.
        assert token_service.get_balance_from_ledger(1, db) == 1000


def test_error_event_from_stream_is_not_published_raw(runtime, monkeypatch):
    # An upstream error event with raw text must not reach subscribers, even
    # though the chat service wrapped it as an event rather than raising.
    def chat_stream(*_args, **_kwargs):
        yield f"data: {json.dumps({'type': 'thinking', 'content': 'Working...'})}\n\n"
        yield f"data: {json.dumps({'type': 'error', 'content': RAW})}\n\n"

    _, turn_id, result, published = _run_turn_with(runtime, monkeypatch, chat_stream)
    _assert_safe(result['content'])
    assert not any(RAW in json.dumps(p) for p in published if p)


def test_turn_ending_without_completion_shows_safe_text(runtime, monkeypatch):
    def chat_stream(*_args, **_kwargs):
        yield f"data: {json.dumps({'type': 'token', 'content': 'partial'})}\n\n"

    _, turn_id, result, _ = _run_turn_with(runtime, monkeypatch, chat_stream)
    _assert_safe(result['content'])
    with runtime.sessions() as db:
        assert db.get(ChatTurn, turn_id).error_message == "Chat turn ended without a completion event"


@pytest.mark.parametrize('message', [
    "Chat capacity is full; reserved tokens were released.",
    "Unable to start chat; reserved tokens were released.",
    "Server restarted. Reserved tokens were released.",
    "This turn reached its token budget. Please shorten the request or start a new turn.",
    SAFE,
])
def test_server_fixed_messages_pass_through(runtime, message):
    from services.chat_turn_service import ChatTurnService, turn_to_payload
    service = ChatTurnService()
    turn_id, _, _ = service.prepare_turn(user_id=1, session_id=None,
                                         body_messages=[{'role': 'user', 'content': 'hello'}])
    with runtime.sessions() as db:
        assert service._fail_turn(db, turn_id, message)['content'] == message
        assert turn_to_payload(db.get(ChatTurn, turn_id))['error_message'] == message
    service._workers.shutdown(wait=True)


def test_budget_message_from_graph_reaches_user(runtime, monkeypatch):
    budget = "This turn reached its token budget. Please shorten the request or start a new turn."

    def chat_stream(*_args, **_kwargs):
        yield f"data: {json.dumps({'type': 'error', 'content': budget})}\n\n"

    _, _, result, _ = _run_turn_with(runtime, monkeypatch, chat_stream)
    assert result['content'] == budget


def test_insufficient_balance_is_unchanged(runtime):
    from services.chat_turn_service import ChatTurnService, InsufficientChatBalance
    with runtime.sessions() as db:
        db.add(User(id=3, email='broke@example.invalid'))
        db.commit()
        token_service.ensure_user_balance(3, db)
        balance = token_service.get_balance_from_ledger(3, db)
        if balance:
            token_service.record_transaction(3, -balance, 'chat_cost', db)
    with pytest.raises(InsufficientChatBalance, match='Insufficient token balance for this turn'):
        ChatTurnService().prepare_turn(user_id=3, session_id=None,
                                       body_messages=[{'role': 'user', 'content': 'hello'}])


@pytest.mark.parametrize('stored', [
    RAW,
    "Chat capacity is full; reserved tokens were released. host=db.internal",
    "Chat settlement could not be committed",
    "",
])
def test_anything_else_is_replaced(stored):
    from services.chat_turn_service import user_facing_error
    _assert_safe(user_facing_error(stored))
    assert user_facing_error(None) is None


def test_chat_service_error_event_is_fixed_text(monkeypatch):
    from services.chat_service import ChatService

    class Agent:
        def stream(self, *_args, **_kwargs):
            raise ConnectionError(RAW)
            yield  # pragma: no cover

    service = ChatService.__new__(ChatService)
    monkeypatch.setattr(service, '_get_agent', lambda: Agent(), raising=False)
    monkeypatch.setattr('services.chat_service._build_system_prompt', lambda *a, **k: '', raising=False)
    events = [json.loads(e.removeprefix('data: ').strip()) for e in service.chat_stream(
        [{'role': 'user', 'content': 'hi'}], user_id=None, db=None, context={})]
    errors = [e for e in events if e.get('type') == 'error']
    assert len(errors) == 1
    _assert_safe(errors[0]['content'])


class _RaisingGraph:
    def __init__(self, exc):
        self.exc = exc

    def stream(self, *_args, **_kwargs):
        raise self.exc
        yield  # pragma: no cover


def _graph_events(monkeypatch, exc):
    from ai_engine.agent import graph as graph_module, lc_tools
    agent = graph_module.FlowDeckAgent.__new__(graph_module.FlowDeckAgent)
    agent.user_store = None
    monkeypatch.setattr(lc_tools, 'get_all_lc_tools', lambda **_kwargs: [])
    monkeypatch.setattr(agent, '_get_graph', lambda _tools: _RaisingGraph(exc), raising=False)
    monkeypatch.setattr(agent, '_make_config', lambda *a, **k: {'configurable': {}}, raising=False)
    monkeypatch.setattr(agent, '_make_initial_state', lambda *a, **k: {}, raising=False)
    return [json.loads(e.removeprefix('data: ').strip())
            for e in agent.stream([{'role': 'user', 'content': 'hi'}], user_id=1)]


def test_graph_node_failure_sends_fixed_text(monkeypatch):
    events = _graph_events(monkeypatch, ConnectionError(RAW))
    assert events == [{'type': 'error', 'content': SAFE}]


def test_graph_budget_failure_keeps_its_own_message(monkeypatch):
    from ai_engine.agent.llm_budget import LLMBudgetExceeded
    budget = "This turn reached its token budget. Please shorten the request or start a new turn."
    events = _graph_events(monkeypatch, LLMBudgetExceeded(budget))
    assert events == [{'type': 'error', 'content': budget}]


def test_graph_stream_loop_failure_sends_fixed_text(monkeypatch):
    from ai_engine.agent import graph as graph_module, lc_tools
    agent = graph_module.FlowDeckAgent.__new__(graph_module.FlowDeckAgent)
    agent.user_store = None
    monkeypatch.setattr(lc_tools, 'get_all_lc_tools', lambda **_kwargs: [])
    monkeypatch.setattr(agent, '_get_graph', lambda _tools: _RaisingGraph(ConnectionError(RAW)), raising=False)
    monkeypatch.setattr(agent, '_make_config', lambda *a, **k: {'configurable': {}}, raising=False)
    monkeypatch.setattr(agent, '_make_initial_state', lambda *a, **k: {}, raising=False)

    # A failure inside the consumer loop (after the thread started) goes
    # through the outer handler at the end of stream().
    def broken_get(*_a, **_k):
        raise OSError(RAW)
    monkeypatch.setattr(graph_module.queue.Queue, 'get', broken_get)
    events = [json.loads(e.removeprefix('data: ').strip())
              for e in agent.stream([{'role': 'user', 'content': 'hi'}], user_id=1)]
    assert events == [{'type': 'error', 'content': SAFE}]
