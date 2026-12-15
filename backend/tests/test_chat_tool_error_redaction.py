"""A failed chat tool shows a fixed plain sentence, never the raw exception text.

Tool output is streamed to the browser as tool_call events and saved with the
chat, and exception text from requests/urllib3 and SQLAlchemy names internal
hosts, ports, URLs and SQL (T-472).
"""
import json
from types import SimpleNamespace

import pytest
import requests
from langchain_core.messages import AIMessage
from sqlalchemy.exc import OperationalError

import ai_engine.tradingagents.datasources.info_service_client as isc
from ai_engine.agent.executor import ToolExecutor
from ai_engine.agent.tool import BaseTool, ExecutionContext, ToolResult, ToolSpec
from ai_engine.agent.tools.market_movers import OUTAGE_MESSAGE, MarketMoversTool
from ai_engine.agent.tools.news import NewsTool
from ai_engine.agent.tools import user_context
from ai_engine.agent.tools.user_context import UserContextTool

RAW_HTTP = (
    "HTTPConnectionPool(host='info-service.internal', port=8000): Max retries "
    "exceeded with url: /api/data/news?ticker=AAPL (Caused by NewConnectionError)"
)
FORBIDDEN = ("info-service.internal", "port=", "SELECT", "/api/data")


def _assert_clean(text):
    for bad in FORBIDDEN:
        assert bad not in text, f"{bad!r} leaked in {text!r}"


def _sql_error():
    return OperationalError(
        "SELECT ai_memory_text FROM user_profiles WHERE user_id = ?", (1,), Exception("database is locked")
    )


@pytest.fixture
def info_down(monkeypatch):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info-service.internal:8000")

    def boom(*a, **k):
        raise requests.ConnectionError(RAW_HTTP)

    monkeypatch.setattr(isc.requests, "get", boom)


def _run_tool_node(lc_tool, name, args):
    """Run the agent's real tool_node; its ToolMessage content is what graph.py
    streams as the tool_call output and chat_turn_service saves."""
    from langgraph.graph import END, START, StateGraph
    from ai_engine.agent.graph import FlowDeckAgent
    from ai_engine.agent.state import AgentState

    graph = FlowDeckAgent(None)._get_graph([lc_tool])
    wrapper = StateGraph(AgentState)
    wrapper.add_node("tool_node", graph.nodes["tool_node"].bound)
    wrapper.add_edge(START, "tool_node")
    wrapper.add_edge("tool_node", END)
    state = {"messages": [AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "c1"}])]}
    config = {"configurable": {"execution_context": ExecutionContext(max_tool_calls=3)}}
    (update,) = wrapper.compile().stream(state, config, stream_mode="updates")
    return update["tool_node"]["messages"][0].content


def test_connection_error_text_is_replaced(info_down):
    result = NewsTool().execute(ExecutionContext(), ticker="AAPL")
    assert result.ok is False
    assert result.error["code"] == "TOOL_ERROR"
    _assert_clean(result.to_str())
    assert "couldn't get data right now" in result.to_str()


def test_streamed_tool_call_output_is_clean(info_down):
    from ai_engine.agent.lc_tools import get_news

    output = _run_tool_node(get_news, "get_news", {"ticker": "AAPL"})
    _assert_clean(output)
    assert "couldn't get data right now" in output


def test_sqlalchemy_error_text_is_replaced(monkeypatch):
    def boom(*a, **k):
        raise _sql_error()

    monkeypatch.setattr(user_context, "_get_user_context", boom)
    result = UserContextTool().execute(ExecutionContext(user_id=1))
    assert result.ok is False
    _assert_clean(result.to_str())
    assert "database is locked" not in result.to_str()


def test_executor_execution_error_is_replaced():
    class Exploding(BaseTool):
        spec = ToolSpec(name="exploding", description="x", input_schema={"type": "object", "properties": {}})

        def execute(self, ctx, **kwargs):
            raise _sql_error()

    result = ToolExecutor().run(Exploding(), ExecutionContext())
    assert result.error["code"] == "EXECUTION_ERROR"
    _assert_clean(result.to_str())


def test_deliberate_outage_message_still_comes_through(monkeypatch):
    class _Resp:
        status_code = 503
        headers = {"Content-Type": "application/json"}

        def raise_for_status(self):
            raise requests.HTTPError("503 error", response=self)

        def json(self):
            return {"detail": "down"}

    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: _Resp())
    result = MarketMoversTool().execute(ExecutionContext(), count=8)
    assert result.error == {"code": "PROVIDER_UNAVAILABLE", "message": OUTAGE_MESSAGE}
    assert OUTAGE_MESSAGE in result.to_str()


def test_history_redacts_rows_saved_with_raw_text():
    from routers import chat

    outage = f"[PROVIDER_UNAVAILABLE] {OUTAGE_MESSAGE}"
    sql = f"[TOOL_ERROR] {_sql_error()}"
    assert "SELECT" in sql  # the saved row really carries SQL
    row = SimpleNamespace(
        id=1, role="assistant", content="answer", sort_order=1, tools_called=3,
        tool_calls_json=json.dumps([
            {"name": "get_news", "input": "{}", "output": f"[TOOL_ERROR] {RAW_HTTP}"},
            {"name": "get_user_context", "input": "{}", "output": sql},
            {"name": "get_daily_market_movers", "input": "{}", "output": outage},
            {"name": "get_ticker_quote", "input": "{}", "output": "AAPL 190.12"},
        ]),
        skill_events_json=json.dumps([
            {"name": "portfolio_health", "steps": [
                {"tool": "get_user_subscriptions", "input": "", "output": f"[EXECUTION_ERROR] {RAW_HTTP}", "ok": False},
            ]},
        ]),
        charts_json=None, follow_up_questions_json=None, model_metadata_json=None, created_at=None,
    )
    out = chat._message_to_out(row)
    dumped = out.model_dump_json()
    _assert_clean(dumped)
    outputs = [e["output"] for e in out.tool_call_events]
    assert outputs[0] == "[TOOL_ERROR] get_news couldn't get data right now."
    assert outputs[2] == outage
    assert outputs[3] == "AAPL 190.12"
    step = out.skill_activation_events[0]["steps"][0]
    assert step["output"] == "[EXECUTION_ERROR] get_user_subscriptions couldn't get data right now."
