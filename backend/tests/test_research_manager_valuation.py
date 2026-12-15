"""The Research Manager prompt carries the Valuation Analyst's headline figures.

The prompt tells the model to build its return percentages on the bear/base/bull fair
values, but those values used to be missing from the prompt, so the returns were guesses.
"""

from __future__ import annotations

from types import SimpleNamespace

from ai_engine.tradingagents.agents.managers import research_manager as rm_module


class _StubLLM:
    def __init__(self):
        self.prompts = []

    def invoke(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return SimpleNamespace(content="stub reply", response_metadata={}, usage_metadata=None)


def _failing_structured_output(llm, schema):
    # Fail the structured call so the node falls back to llm.invoke and we see the prompt.
    class _Structured:
        def invoke(self, prompt, config=None):
            raise ValueError("stub: no structured answer")

    return _Structured()


def _prompt_for(monkeypatch, **valuation):
    monkeypatch.setattr(rm_module, "structured_output", _failing_structured_output)
    state = {
        "market_report": "Market data",
        "sentiment_report": "Sentiment data",
        "fundamentals_report": "Fundamentals data",
        "valuation_report": "FULL VALUATION REPORT TEXT",
        "events_report": "Events data",
        "investment_debate_state": {"history": "Debate history", "count": 1},
        **valuation,
    }
    llm = _StubLLM()
    rm_module.create_research_manager(llm)(state)
    assert len(llm.prompts) == 1
    return llm.prompts[0]


def test_prompt_has_fair_values_score_and_price(monkeypatch):
    # current_discount_pct = (base - price) / base * 100 -> price = 200 * (1 - 0.25) = 150
    prompt = _prompt_for(
        monkeypatch,
        fair_value_bear=120.5,
        fair_value_base=200.0,
        fair_value_bull=1234.0,
        valuation_score=4,
        current_discount_pct=25.0,
    )
    assert (
        "Valuation Analyst figures:\n"
        "- Bear-case fair value: 120.50\n"
        "- Base-case fair value: 200.00\n"
        "- Bull-case fair value: 1,234.00\n"
        "- Valuation score (1-5): 4\n"
        "- Current price used by the valuation: 150.00\n"
    ) in prompt
    assert "not available" not in prompt
    # Only the headline numbers, not the whole report.
    assert "FULL VALUATION REPORT TEXT" not in prompt


def test_prompt_says_not_available_when_values_missing(monkeypatch):
    prompt = _prompt_for(monkeypatch)
    assert "Valuation figures: not available" in prompt
    assert "Do NOT invent return percentages from fair values" in prompt
    assert "Valuation Analyst figures:" not in prompt


def test_refused_valuation_counts_as_not_available(monkeypatch):
    # A valuation that refused to compute leaves every fair value None but still has a score key.
    prompt = _prompt_for(
        monkeypatch,
        fair_value_bear=None,
        fair_value_base=None,
        fair_value_bull=None,
        valuation_score=None,
        current_discount_pct=None,
    )
    assert "Valuation figures: not available" in prompt


def test_missing_scenarios_and_price_are_marked_not_guessed(monkeypatch):
    prompt = _prompt_for(
        monkeypatch,
        fair_value_bear=None,
        fair_value_base=80.0,
        fair_value_bull=None,
        valuation_score=3,
    )
    assert "- Bear-case fair value: n/a\n" in prompt
    assert "- Bull-case fair value: n/a\n" in prompt
    assert "- Current price used by the valuation: n/a\n" in prompt
    assert "do NOT invent return percentages from these fair values" in prompt


# --- Saved return scenarios come from the fair values, not the model ---------------


def _made_up_structured_output(llm, schema):
    # The model answers with return figures of its own; the node must ignore them.
    class _Structured:
        def invoke(self, prompt, config=None):
            return SimpleNamespace(
                investment_plan="plan",
                recommendation="BUY",
                recommendation_score=4,
                bull_summary=[],
                bear_summary=[],
                neutral_summary=[],
                key_takeaways=[],
                expected_return_pct=42.0,
                bear_case_return_pct=-33.0,
                bull_case_return_pct=99.0,
            )

    return _Structured()


def _run(monkeypatch, structured=_made_up_structured_output, **valuation):
    monkeypatch.setattr(rm_module, "structured_output", structured)
    state = {
        "market_report": "Market data",
        "sentiment_report": "Sentiment data",
        "fundamentals_report": "Fundamentals data",
        "events_report": "Events data",
        "investment_debate_state": {"history": "Debate history", "count": 1},
        **valuation,
    }
    return rm_module.create_research_manager(_StubLLM())(state)


def _returns(out):
    keys = ("bear_case_return_pct", "expected_return_pct", "bull_case_return_pct")
    saved = tuple(out[k] for k in keys)
    step = tuple(out["report_steps_by_report"]["investment_plan"][0]["extra"][k] for k in keys)
    assert saved == step
    return saved


def test_saved_returns_are_computed_from_fair_values(monkeypatch):
    # price = 200 * (1 - 25/100) = 150
    out = _run(
        monkeypatch,
        fair_value_bear=120.0,
        fair_value_base=200.0,
        fair_value_bull=262.5,
        current_discount_pct=25.0,
    )
    # (120/150-1)*100 = -20.0, (200/150-1)*100 = 33.33.. -> 33.3, (262.5/150-1)*100 = 75.0
    assert _returns(out) == (-20.0, 33.3, 75.0)


def test_saved_returns_are_none_without_fair_values(monkeypatch):
    out = _run(monkeypatch)
    assert _returns(out) == (None, None, None)
    out = _run(
        monkeypatch,
        fair_value_bear=None,
        fair_value_base=None,
        fair_value_bull=None,
        current_discount_pct=None,
    )
    assert _returns(out) == (None, None, None)


def test_saved_returns_are_none_without_price(monkeypatch):
    out = _run(monkeypatch, fair_value_bear=90.0, fair_value_base=100.0, fair_value_bull=110.0)
    assert _returns(out) == (None, None, None)


def test_missing_bear_only_blanks_bear(monkeypatch):
    out = _run(
        monkeypatch,
        fair_value_bear=None,
        fair_value_base=200.0,
        fair_value_bull=262.5,
        current_discount_pct=25.0,
    )
    assert _returns(out) == (None, 33.3, 75.0)


def test_fallback_path_also_uses_computed_returns(monkeypatch):
    out = _run(
        monkeypatch,
        structured=_failing_structured_output,
        fair_value_bear=120.0,
        fair_value_base=200.0,
        fair_value_bull=262.5,
        current_discount_pct=25.0,
    )
    assert _returns(out) == (-20.0, 33.3, 75.0)


def test_prompt_no_longer_asks_model_for_returns(monkeypatch):
    prompt = _prompt_for(monkeypatch)
    assert "MUST provide numerical return expectations" not in prompt
    assert "expected_return_pct" not in prompt
    assert "from the debate" not in prompt
    assert "debate alone" not in prompt
    assert "expected_return_pct" not in rm_module.ResearchManagerOutput.model_fields
