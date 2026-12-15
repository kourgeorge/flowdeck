"""
Since T-450 the Research Manager builds the return scenarios from the Valuation
Analyst's saved fair values and current_discount_pct. Those used to be the model's
copies, and a misquote (easy on LiteLLM/GPT-6, which ignores the schema) turned a
-20% return into +20%. These tests check the saved figures are the calculator's,
while the model's text and valuation_score stay as the model wrote them.
No LLM is called: the loop runs on a fake model.
"""

import json

from ai_engine.tradingagents.agents.analysts.prompts import VALUATION_ANALYST_SYSTEM_MESSAGE
from ai_engine.tradingagents.agents.analysts.self_contained_analyst import (
    _enforce_tool_na_scenarios,
    run_self_contained_analyst,
)
from ai_engine.tradingagents.agents.analysts.valuation_analyst import ValuationAnalysisOutput
from ai_engine.tradingagents.agents.managers.research_manager import valuation_returns

from tests.test_valuation_unavailable import (
    FakeLLM,
    _base_state,
    _build_prompt,
    _calculator_call_message,
    _healthy_valuation_output,
    _no_tool_calls_message,
)


def _tool_returning(payload: dict):
    def calculate_multi_method_valuation(ticker: str) -> str:
        """Named to match the real tool: tool_map keys off __name__."""
        return json.dumps(payload)

    return calculate_multi_method_valuation


def _misquoting_model_output():
    out = _healthy_valuation_output(report="Model's own narrative.", fair_value_base=150.0)
    out.fair_value_bear = 130.0
    out.fair_value_bull = 190.0
    out.current_discount_pct = 16.7
    return out


def _run(tool_payload):
    llm = FakeLLM(
        think_responses=[_calculator_call_message("TEST"), _no_tool_calls_message()],
        structured_responses=[_misquoting_model_output()],
    )
    return run_self_contained_analyst(
        state=_base_state(),
        llm=llm,
        tools=[_tool_returning(tool_payload)],
        prompt_builder=_build_prompt,
        structured_output_class=ValuationAnalysisOutput,
        score_field="valuation_score",
        report_field="valuation_report",
        agent_name="Valuation Analyst",
        max_iterations=2,
    )


def test_saved_figures_are_the_calculators():
    result = _run({
        "valuation_available": True,
        "fair_value_base": 100.0,
        "fair_value_bear": 80.0,
        "fair_value_bull": 120.0,
        "current_discount_pct": -25.0,
        "valuation_score": 1,
    })

    assert result["fair_value_base"] == 100.0
    assert result["fair_value_bear"] == 80.0
    assert result["fair_value_bull"] == 120.0
    assert result["current_discount_pct"] == -25.0
    # Price = 100 * 1.25 = 125, so returns are 100/125, 80/125, 120/125 - 1.
    assert valuation_returns(result) == {
        "expected_return_pct": -20.0,
        "bear_case_return_pct": -36.0,
        "bull_case_return_pct": -4.0,
    }
    # The model's text and score are left alone.
    assert result["valuation_report"] == "Model's own narrative."
    assert result["valuation_score"] == 3


def test_tool_bear_none_blanks_bear():
    result = _run({
        "valuation_available": True,
        "fair_value_base": 100.0,
        "fair_value_bear": None,
        "fair_value_bull": 120.0,
        "current_discount_pct": -25.0,
    })

    assert result["fair_value_bear"] is None
    assert result["fair_value_base"] == 100.0
    assert result["fair_value_bull"] == 120.0
    assert valuation_returns(result)["bear_case_return_pct"] is None


def test_no_tool_result_keeps_model_values():
    state = {
        "fair_value_base": 150.0,
        "fair_value_bear": 130.0,
        "fair_value_bull": 190.0,
        "current_discount_pct": 16.7,
    }
    assert _enforce_tool_na_scenarios(dict(state), None) == state
    # A tool payload without these keys says nothing about them either.
    assert _enforce_tool_na_scenarios(dict(state), {"valuation_available": True}) == state


def test_prompt_asks_model_to_copy_discount_not_recompute():
    text = VALUATION_ANALYST_SYSTEM_MESSAGE
    assert "Calculate from current_discount_pct" not in text
    assert "do NOT recompute it" in text
