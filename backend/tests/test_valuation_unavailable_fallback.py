"""
The valuation analyst's "refuse to compute" gate must also cover the narrative
fallback. Before the fix the gate only ran when structured output worked, so on
the LiteLLM chatgpt/ route (structured output fails there) a calculator that said
valuation_available false still let the narrative reply's made-up fair value
("NVDA fair value is $250 ... Undervalued") be saved as the valuation report.
"""

from typing import List

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from ai_engine.tradingagents.agents.analysts.self_contained_analyst import (
    run_self_contained_analyst,
)
from ai_engine.tradingagents.agents.analysts.valuation_analyst import (
    ValuationAnalysisOutput,
)
from tests.test_analyst_final_report import _FailingStructuredLLM, _build_prompt


_MADE_UP = "NVDA fair value is $250, 40% upside. Undervalued."


class _ScriptedFailingLLM(_FailingStructuredLLM):
    """Same fake as the final-report tests, but the tool loop follows a script."""

    def __init__(self, think_responses: List[AIMessage], narrative_replies: List[AIMessage]):
        super().__init__(narrative_replies)
        self._think_responses = list(think_responses)

    def bind_tools(self, tools):
        response = self._think_responses.pop(0)
        return RunnableLambda(lambda _input, **kwargs: response)


def _calculator_call() -> AIMessage:
    return AIMessage(content="", tool_calls=[{
        "name": "calculate_multi_method_valuation",
        "args": {"ticker": "NVDA"},
        "id": "call_1",
        "type": "tool_call",
    }])


def _no_tools() -> AIMessage:
    return AIMessage(content="", tool_calls=[])


def _run(llm, calculator):
    return run_self_contained_analyst(
        state={"trade_date": "2026-12-10", "company_of_interest": "NVDA"},
        llm=llm,
        tools=[calculator],
        prompt_builder=_build_prompt,
        structured_output_class=ValuationAnalysisOutput,
        score_field="valuation_score",
        report_field="valuation_report",
        agent_name="Valuation Analyst",
        max_iterations=2,
    )


def _assert_refused(result, reason_fragment):
    report = result["valuation_report"]
    assert report.startswith("Valuation for NVDA is unavailable:")
    assert reason_fragment in report
    assert "$250" not in report
    assert result["valuation_score"] is None
    assert result["valuation_key_takeaways"] == []
    assert result["fair_value_base"] is None
    assert result["fair_value_bull"] is None
    assert result["fair_value_bear"] is None
    assert result["current_discount_pct"] is None
    assert result["dcf"] == {"bear": None, "base": None, "bull": None}
    assert result["valuation_conviction"] == "UNAVAILABLE"
    assert result["probability_distribution"] == {}
    assert len(result["valuation_key_assumptions"]) == 1
    assert "VALUATION_UNAVAILABLE" in result["valuation_key_assumptions"][0]
    # No narrative call, so no narrative usage was added.
    assert result["report_usage"]["valuation_report"]["total_tokens"] == 0


def test_calculator_unavailable_and_structured_fails_refuses_without_narrative():
    def calculate_multi_method_valuation(ticker: str) -> str:
        return '{"valuation_available": false, "valuation_unavailable_reason": "no shares outstanding"}'

    llm = _ScriptedFailingLLM(
        think_responses=[_calculator_call(), _no_tools()],
        narrative_replies=[AIMessage(content=_MADE_UP)],
    )

    result = _run(llm, calculate_multi_method_valuation)

    _assert_refused(result, "no shares outstanding")
    assert llm.narrative_inputs == []


def test_calculator_never_called_after_nudge_and_structured_fails_refuses():
    def calculate_multi_method_valuation(ticker: str) -> str:
        raise AssertionError("never called in this test")

    llm = _ScriptedFailingLLM(
        # main loop (2 iterations) then the nudge: never asks for the calculator
        think_responses=[_no_tools(), _no_tools()],
        narrative_replies=[AIMessage(content=_MADE_UP)],
    )

    result = _run(llm, calculate_multi_method_valuation)

    _assert_refused(result, "never called")
    assert llm.narrative_inputs == []


def test_real_valuation_with_failed_structured_output_keeps_narrative():
    def calculate_multi_method_valuation(ticker: str) -> str:
        return '{"valuation_available": true, "fair_value_base": 250.0}'

    llm = _ScriptedFailingLLM(
        think_responses=[_calculator_call(), _no_tools()],
        narrative_replies=[AIMessage(content=_MADE_UP)],
    )

    result = _run(llm, calculate_multi_method_valuation)

    assert result["valuation_report"] == _MADE_UP
    assert result["valuation_score"] is None
    assert len(llm.narrative_inputs) == 1
