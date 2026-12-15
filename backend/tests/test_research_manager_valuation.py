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
