"""
Since T-450 the Research Manager builds the return scenarios from the Valuation
Analyst's saved fair values and current_discount_pct. Those used to be the model's
copies, and a misquote (easy on LiteLLM/GPT-6, which ignores the schema) turned a
-20% return into +20%. These tests check the saved figures, and since T-455 the
valuation_score and valuation_conviction, are the calculator's, while the model's
text stays as the model wrote it.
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
    # The model's text is left alone; the score is the calculator's (T-455).
    assert result["valuation_report"] == "Model's own narrative."
    assert result["valuation_score"] == 1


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


_TOOL_BRIDGE = {
    "current_price": 125.0, "growth_premium": -10.0, "multiple_expansion": -5.0,
    "risk_discount": -10.0, "fair_value": 100.0,
}


def _tool_range(name, low, high):
    return {
        "parameter_name": name, "base_value": 0.1, "delta_absolute": 0.01,
        "delta_percent": 10.0, "low_value": 0.09, "high_value": 0.11,
        "fair_value_low": low, "fair_value_high": high, "fair_value_range_pct": 20.0,
    }


def test_bridge_sensitivity_and_methods_are_the_calculators():
    # The model's copies (_healthy_valuation_output) differ on all five: bridge ends at
    # 150, sensitivity has all four ranges, dcf/pe_comps/ev_ebitda are 110-195.
    tool_sensitivity = {
        "fcf_growth_rate": _tool_range("fcf_growth_rate", 90.0, 110.0),
        "wacc": _tool_range("wacc", 85.0, 115.0),
        "terminal_growth": None,
        "exit_multiple": None,
    }
    result = _run({
        "valuation_available": True,
        "fair_value_base": 100.0,
        "fair_value_bear": None,
        "fair_value_bull": 120.0,
        "current_discount_pct": -25.0,
        "dcf": {"bear": None, "base": 95.0, "bull": 118.0},
        "pe_comps": {"bear": 82.0, "base": 102.0, "bull": 121.0},
        "ev_ebitda": {"bear": None, "base": None, "bull": None},
        "valuation_bridge": _TOOL_BRIDGE,
        "valuation_sensitivity": tool_sensitivity,
        "valuation_conviction": "high",
        "valuation_score": 1,
    })

    assert result["valuation_bridge"] == _TOOL_BRIDGE
    assert result["valuation_bridge"]["fair_value"] == result["fair_value_base"]
    assert result["valuation_sensitivity"] == tool_sensitivity
    # Ranges the calculator refused to compute stay empty, not the model's numbers.
    assert result["valuation_sensitivity"]["terminal_growth"] is None
    assert result["valuation_sensitivity"]["exit_multiple"] is None
    assert result["dcf"] == {"bear": None, "base": 95.0, "bull": 118.0}
    assert result["pe_comps"] == {"bear": 82.0, "base": 102.0, "bull": 121.0}
    assert result["ev_ebitda"] == {"bear": None, "base": None, "bull": None}
    # The model said 3 / "medium"; the calculator's 1 / "high" is saved (T-455).
    assert result["valuation_conviction"] == "high"
    assert result["valuation_score"] == 1


def test_tool_empty_bridge_and_sensitivity_win():
    state = {
        "valuation_bridge": dict(_TOOL_BRIDGE, fair_value=150.0),
        "valuation_sensitivity": {"wacc": _tool_range("wacc", 140.0, 160.0)},
        "dcf": {"bear": 110.0, "base": 150.0, "bull": 190.0},
    }
    out = _enforce_tool_na_scenarios(
        dict(state), {"valuation_bridge": {}, "valuation_sensitivity": None, "dcf": None}
    )
    assert out["valuation_bridge"] == {}
    assert out["valuation_sensitivity"] is None
    assert out["dcf"] is None


def test_no_tool_result_keeps_model_bridge_sensitivity_and_methods():
    state = {
        "valuation_bridge": dict(_TOOL_BRIDGE, fair_value=150.0),
        "valuation_sensitivity": {"wacc": _tool_range("wacc", 140.0, 160.0)},
        "dcf": {"bear": 110.0, "base": 150.0, "bull": 190.0},
        "pe_comps": {"bear": 115.0, "base": 155.0, "bull": 195.0},
        "ev_ebitda": {"bear": 105.0, "base": 145.0, "bull": 185.0},
        "valuation_conviction": "medium",
    }
    expected = json.loads(json.dumps(state))
    assert _enforce_tool_na_scenarios(json.loads(json.dumps(state)), None) == expected
    assert _enforce_tool_na_scenarios(
        json.loads(json.dumps(state)), {"valuation_available": True}
    ) == expected


def test_prompt_asks_model_to_copy_discount_not_recompute():
    text = VALUATION_ANALYST_SYSTEM_MESSAGE
    assert "Calculate from current_discount_pct" not in text
    assert "do NOT recompute it" in text


def test_score_and_conviction_are_the_calculators():
    result = _run({
        "valuation_available": True,
        "fair_value_base": 100.0,
        "current_discount_pct": -25.0,
        "valuation_score": 1,
        "valuation_conviction": "high",
    })

    assert result["valuation_score"] == 1
    assert result["valuation_conviction"] == "high"
    steps = result["report_steps_by_report"]["valuation_report"]
    assert steps[-1]["extra"]["score"] == 1


def test_no_tool_result_keeps_model_score_and_conviction():
    # The model wrote 3 / "medium" (_healthy_valuation_output). A tool result that
    # lacks the two keys says nothing about them.
    result = _run({
        "valuation_available": True,
        "fair_value_base": 100.0,
        "current_discount_pct": -25.0,
    })
    assert result["valuation_score"] == 3
    assert result["valuation_conviction"] == "medium"

    state = {"valuation_score": 3, "valuation_conviction": "medium"}
    assert _enforce_tool_na_scenarios(dict(state), None) == state
    assert _enforce_tool_na_scenarios(dict(state), {"valuation_available": True}) == state


def test_every_tool_score_and_conviction_overwrites_model():
    # No calculator answer leaves the model's 3 / "medium" in place.
    for score in (1, 2, 4, 5):
        for conviction in ("high", "low"):
            out = _enforce_tool_na_scenarios(
                {"valuation_score": 3, "valuation_conviction": "medium"},
                {"valuation_score": score, "valuation_conviction": conviction},
            )
            assert out == {"valuation_score": score, "valuation_conviction": conviction}


def test_prompt_asks_model_to_copy_score_and_conviction():
    text = VALUATION_ANALYST_SYSTEM_MESSAGE
    assert "Copy the `valuation_score` returned by `calculate_multi_method_valuation` exactly" in text
    assert "Copy the `valuation_conviction` returned by `calculate_multi_method_valuation` exactly" in text
    assert "Reduce conviction" not in text
