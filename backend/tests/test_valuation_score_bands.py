"""The valuation prompt and schema must show the same score bands as _deterministic_score (T-428)."""

import re

import pytest

from ai_engine.tradingagents.agents.analysts.prompts import VALUATION_ANALYST_SYSTEM_MESSAGE
from ai_engine.tradingagents.agents.analysts.valuation_analyst import ValuationAnalysisOutput
from ai_engine.tradingagents.agents.utils.valuation.scoring import (
    VALUATION_SCORE_BANDS,
    VALUATION_SCORE_CONVICTION_RULE,
    _deterministic_score,
)


@pytest.mark.parametrize(
    "discount, conviction, expected",
    [
        # 7% below fair value is "fairly valued" in the tool; the old prompt said 4.
        (7, "low", 2), (7, "medium", 3), (7, "high", 3),
        (12, "low", 3), (12, "medium", 4), (12, "high", 5),
        (-15, "low", 1), (-15, "medium", 2), (-15, "high", 2),
        (30, "low", 4), (30, "medium", 5), (30, "high", 5),
    ],
)
def test_deterministic_score(discount, conviction, expected):
    assert _deterministic_score(discount, conviction) == expected


def _score_section(text):
    start = text.index("valuation_score")
    end = text.index("**Conviction:", start)
    return text[start:end]


def _texts():
    schema_desc = ValuationAnalysisOutput.model_fields["valuation_score"].description
    return [_score_section(VALUATION_ANALYST_SYSTEM_MESSAGE), schema_desc]


def _percents(text):
    return {float(m) for m in re.findall(r"(-?\d+(?:\.\d+)?)%", text)}


@pytest.mark.parametrize("which", [0, 1])
def test_prompt_and_schema_use_the_constant_bands(which):
    text = _texts()[which]
    assert _percents(text) == {lower for lower, _s, _l in VALUATION_SCORE_BANDS}
    for lower, score, label in VALUATION_SCORE_BANDS:
        assert f"{score}: {label}" in text
    assert VALUATION_SCORE_CONVICTION_RULE in text
    for stale in ("±5%", "5-25%", "5-20%"):
        assert stale not in text


def test_prompt_has_no_leftover_marker_or_braces():
    assert "__VALUATION_SCORE_BANDS__" not in VALUATION_ANALYST_SYSTEM_MESSAGE
    section = _score_section(VALUATION_ANALYST_SYSTEM_MESSAGE)
    # The message goes into a ChatPromptTemplate, which reads braces as variables.
    assert "{" not in section and "}" not in section
