"""
Since T-231 calculate_multi_method_valuation returns a null bear/bull fair value
when any weighted method has no real value in that case, and then leaves
probability_distribution / scenario_interpretation empty. The valuation prompt
used to call those REQUIRED floats, which pushed the model to invent numbers.

These tests check (1) the prompt now allows and asks for null / "n/a", and (2)
the code guard in run_self_contained_analyst overwrites any number the model
made up with the tool's None / {} anyway, while leaving normal results alone.
No LLM is called: the loop runs on a fake model.
"""

import json

from ai_engine.tradingagents.agents.analysts.prompts import VALUATION_ANALYST_SYSTEM_MESSAGE
from ai_engine.tradingagents.agents.analysts.self_contained_analyst import (
    _enforce_tool_na_scenarios,
    run_self_contained_analyst,
)
from ai_engine.tradingagents.agents.analysts.valuation_analyst import ValuationAnalysisOutput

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


def _run(tool, model_output):
    llm = FakeLLM(
        think_responses=[_calculator_call_message("TEST"), _no_tool_calls_message()],
        structured_responses=[model_output],
    )
    return run_self_contained_analyst(
        state=_base_state(),
        llm=llm,
        tools=[tool],
        prompt_builder=_build_prompt,
        structured_output_class=ValuationAnalysisOutput,
        score_field="valuation_score",
        report_field="valuation_report",
        agent_name="Valuation Analyst",
        max_iterations=2,
    )


def test_prompt_no_longer_requires_distribution_unconditionally():
    text = VALUATION_ANALYST_SYSTEM_MESSAGE
    assert "### 3. Probability Distribution (REQUIRED)" not in text
    assert "### 4. Scenario Interpretation (REQUIRED)" not in text
    assert "You MUST provide probability-weighted analysis" not in text
    assert "empty `probability_distribution`" in text
    assert "empty `scenario_interpretation`" in text
    assert "Never fill in numbers" in text


def test_prompt_allows_null_bear_and_bull_fair_values():
    text = VALUATION_ANALYST_SYSTEM_MESSAGE
    assert "**fair_value_bear**: Float (" not in text
    assert "**fair_value_bull**: Float (" not in text
    for field in ("fair_value_bear", "fair_value_bull"):
        line = next(l for l in text.splitlines() if f"**{field}**" in l)
        assert "null" in line
        assert '"n/a"' in line


def test_guard_blanks_made_up_bear_and_distribution_when_tool_said_na():
    tool = _tool_returning({
        "valuation_available": True,
        "fair_value_bear": None,
        "fair_value_base": 150.0,
        "fair_value_bull": 180.0,
        "probability_distribution": {},
        "scenario_interpretation": {},
        "valuation_key_assumptions": ["Bear case n/a: DCF bear cash flows do not cover net debt"],
    })
    model_output = _healthy_valuation_output()
    model_output.fair_value_bear = 12.3  # invented by the model

    result = _run(tool, model_output)

    assert result["fair_value_bear"] is None
    assert result["probability_distribution"] == {}
    assert result["scenario_interpretation"] == {}
    # Values the tool did compute are kept.
    assert result["fair_value_base"] == 150.0
    assert result["fair_value_bull"] == 180.0
    assert result["valuation_score"] == 3


def test_guard_keeps_model_values_when_tool_result_is_normal():
    tool = _tool_returning({
        "valuation_available": True,
        "fair_value_bear": 120.0,
        "fair_value_base": 150.0,
        "fair_value_bull": 180.0,
        "probability_distribution": {"p10": 110.0, "p50": 150.0, "p90": 190.0},
        "scenario_interpretation": {"market_implied_scenario": "base"},
    })

    result = _run(tool, _healthy_valuation_output())

    assert result["fair_value_bear"] == 120.0
    assert result["fair_value_bull"] == 180.0
    assert result["probability_distribution"]["p10"] == 110.0
    assert result["scenario_interpretation"]["market_implied_scenario"] == "base"


def test_guard_ignores_fields_the_tool_did_not_return():
    # The index/ETF path has no distribution key at all; that is not an "n/a".
    state = {"fair_value_bear": 1.0, "probability_distribution": {"p10": 1.0}}
    out = _enforce_tool_na_scenarios(dict(state), {"fair_value_bull": None})
    assert out == state
    assert _enforce_tool_na_scenarios(dict(state), "not json") == state
