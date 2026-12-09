"""Guards for the langchain/langgraph 1.x upgrade (T-182).

No network: models are built against a dead local URL and graphs are only compiled.
"""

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

    from ai_engine.agent.graph import build_graph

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
