"""Guards for the langchain/langgraph 1.x upgrade (T-182).

No network: models are built against a dead local URL and graphs are only compiled.
"""

import asyncio
import importlib

import pytest
from pydantic import BaseModel

from ai_engine.llm_provider import get_llm, structured_output


class _Out(BaseModel):
    answer: str


def _method(chain) -> str:
    # with_structured_output returns model.bind(...) | parser; the binding records
    # the method it used, and function_calling also forces a tool_choice.
    return chain.first.kwargs["ls_structured_output_format"]["kwargs"]["method"]


@pytest.fixture
def openai_compatible_llms(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CEREBRAS_API_KEY", "test-key")
    monkeypatch.delenv("CEREBRAS_API_BASE", raising=False)
    return {
        provider: get_llm(
            "quick",
            {"llm_provider": provider, "quick_think_llm": "gpt-6-luna", "backend_url": "http://127.0.0.1:1"},
        )
        for provider in ("openai", "azure", "cerebras")
    }


def test_structured_output_forces_function_calling_on_openai_compatible_models(openai_compatible_llms):
    # GPT-6 on LiteLLM ignores json_schema, so every BaseChatOpenAI must get a forced tool call.
    from langchain_openai.chat_models.base import BaseChatOpenAI

    for provider, llm in openai_compatible_llms.items():
        assert isinstance(llm, BaseChatOpenAI), provider
        chain = structured_output(llm, _Out)
        assert _method(chain) == "function_calling", provider
        assert chain.first.kwargs["tool_choice"]["function"]["name"] == "_Out", provider
        assert "response_format" not in chain.first.kwargs, provider


def test_plain_chatopenai_still_defaults_to_json_schema(openai_compatible_llms):
    # Shows the helper is what keeps LiteLLM working: left alone, ChatOpenAI 1.x
    # still sends response_format, which the LiteLLM chatgpt/ route ignores.
    assert _method(openai_compatible_llms["openai"].with_structured_output(_Out)) == "json_schema"


def test_cerebras_uses_cerebras_endpoint(openai_compatible_llms):
    llm = openai_compatible_llms["cerebras"]
    assert str(llm.root_client.base_url).startswith("https://api.cerebras.ai/v1")


@pytest.mark.parametrize(
    "module, attr",
    [
        ("ai_engine.stock_deep_research.graph", "stock_researcher_graph"),
        ("ai_engine.stock_deep_research.graph", "researcher_subgraph"),
        ("ai_engine.stock_deep_research.graph", "supervisor_subgraph"),
        ("ai_engine.portfolio_deep_research.graph", "portfolio_research_graph"),
    ],
)
def test_module_level_graphs_compile(module, attr):
    from langgraph.graph.state import CompiledStateGraph

    graph = getattr(importlib.import_module(module), attr)
    assert isinstance(graph, CompiledStateGraph)
    assert graph.nodes


def test_chat_agent_graph_compiles():
    from langgraph.graph.state import CompiledStateGraph

    from langgraph.graph import END, START, StateGraph

    from ai_engine.agent.graph import AgentState, build_graph

    assert isinstance(build_graph([]), CompiledStateGraph)


@pytest.mark.parametrize("parallel", [True, False])
def test_trading_graph_compiles_with_all_analysts(openai_compatible_llms, parallel):
    from ai_engine.tradingagents.graph.conditional_logic import ConditionalLogic
    from ai_engine.tradingagents.graph.setup import GraphSetup

    llm = openai_compatible_llms["openai"]
    setup = GraphSetup(llm, llm, None, None, None, None, None, ConditionalLogic(max_debate_rounds=1))
    graph = setup.setup_graph(
        ["market", "social", "fundamentals", "technical", "sec", "valuation"],
        parallel_analysts=parallel,
    )
    assert "Bull Researcher" in graph.nodes


def test_trading_graph_module_imports():
    importlib.import_module("ai_engine.tradingagents.graph.trading_graph")


def test_openai_callback_still_available():
    # stocks_discovery and briefing runners read token counts and cost from it.
    from langchain_community.callbacks import get_openai_callback

    with get_openai_callback() as cb:
        pass
    assert cb.total_tokens == 0 and cb.total_cost == 0


def test_anthropic_timeout_is_a_client_setting_not_a_request_field(monkeypatch):
    # langchain-anthropic 1.x names the field "timeout"; "request_timeout" ended up in
    # model_kwargs, i.e. in every Messages API request body.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    llm = get_llm("quick", {"llm_provider": "anthropic", "quick_think_llm": "claude-x"}, request_timeout=42)
    assert llm.default_request_timeout == 42
    assert "request_timeout" not in llm.model_kwargs


@pytest.fixture
def fake_openai_server():
    """Local OpenAI-style server that records request paths.

    Answers /chat/completions with a tool call (so structured_output parses) and
    /responses with a 400, so a call routed to the Responses API fails loudly.
    """
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    paths = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, payload):
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            path = self.path.split("?", 1)[0]  # Azure appends ?api-version=...
            paths.append(path)
            if not path.endswith("/chat/completions"):
                self._send(400, {"error": {"message": "only chat/completions here"}})
                return
            msg = {"role": "assistant", "content": "hello"}
            if body.get("tools"):
                name = body["tools"][0]["function"]["name"]
                msg = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "c1", "type": "function",
                                    "function": {"name": name, "arguments": json.dumps({"answer": "42"})}}],
                }
            self._send(200, {
                "id": "x", "object": "chat.completion", "created": 1, "model": body.get("model"),
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", paths
    finally:
        server.shutdown()


@pytest.mark.parametrize("provider", ["openai", "azure", "cerebras"])
def test_gpt6_tool_calls_stay_on_chat_completions(monkeypatch, fake_openai_server, provider):
    # langchain-openai 1.x sends gpt-6* requests with tools to /responses unless told
    # not to; the LiteLLM chatgpt/ route is only known to work on /chat/completions.
    from langchain_core.tools import tool

    url, paths = fake_openai_server
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", url.removesuffix("/v1"))
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CEREBRAS_API_KEY", "test-key")
    monkeypatch.setenv("CEREBRAS_API_BASE", url)
    llm = get_llm("quick", {"llm_provider": provider, "quick_think_llm": "gpt-6-luna", "backend_url": url})

    @tool
    def lookup(q: str) -> str:
        """Look something up."""
        return q

    assert structured_output(llm, _Out).invoke("hi") == _Out(answer="42")
    assert llm.bind_tools([lookup]).invoke("hi").tool_calls
    assert len(paths) == 2
    assert all(p.endswith("/chat/completions") for p in paths), paths


def _fake_tool_calling_model(tool_name, args):
    # First turn calls the tool, second turn answers: enough to see whether the
    # agent survives a raising tool.
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    class _Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    return _Model(
        messages=iter(
            [
                AIMessage(content="", tool_calls=[{"name": tool_name, "args": args, "id": "call-1"}]),
                AIMessage(content="done"),
            ]
        )
    )


def test_portfolio_research_turns_tool_errors_into_tool_messages(monkeypatch):
    # langgraph-prebuilt 0.2.x sent any tool error back to the model; 1.x re-raises
    # all but bad-argument errors. get_latest_reports raises ValueError without
    # INFO_SERVICE_URL, which must not fail the research node.
    from langchain_core.messages import ToolMessage

    import ai_engine.portfolio_deep_research.graph as pdr

    monkeypatch.delenv("INFO_SERVICE_URL", raising=False)
    monkeypatch.setattr(pdr, "get_all_tools", lambda cfg: [pdr.get_latest_reports])
    monkeypatch.setattr(
        pdr, "_get_llm", lambda role, config=None: _fake_tool_calling_model("get_latest_reports", {"tickers": "AAPL"})
    )
    seen = {}
    orig = pdr._sources_from_agent_messages

    def _spy(messages):
        seen["messages"] = messages
        return orig(messages)

    monkeypatch.setattr(pdr, "_sources_from_agent_messages", _spy)

    out = asyncio.run(pdr.research({"plan": ["p"], "user_query": "q", "tickers": ["AAPL"]}, {"configurable": {}}))

    tool_msgs = [m for m in seen["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].status == "error"
    assert "INFO_SERVICE_URL is not set" in tool_msgs[0].content
    assert seen["messages"][-1].content == "done"
    assert "sources" in out


def test_chat_agent_tool_node_turns_tool_errors_into_tool_messages():
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool

    from langgraph.graph import END, START, StateGraph

    from ai_engine.agent.graph import AgentState, build_graph

    @tool
    def boom(x: str) -> str:
        """Always fails."""
        raise RuntimeError("upstream down")

    # ToolNode needs a langgraph runtime, so run the real tool_node in a one-node graph.
    node = build_graph([boom]).builder.nodes["tool_node"].runnable
    g = StateGraph(AgentState)
    g.add_node("tool_node", node)
    g.add_edge(START, "tool_node")
    g.add_edge("tool_node", END)
    state = {"messages": [AIMessage(content="", tool_calls=[{"name": "boom", "args": {"x": "a"}, "id": "c1"}])]}
    config = {"configurable": {"execution_context": SimpleNamespace(budget=SimpleNamespace(used=1))}}

    result = g.compile().invoke(state, config)

    msg = result["messages"][-1]
    assert msg.status == "error" and "upstream down" in msg.content
    assert result["tool_calls_made"] == 1
