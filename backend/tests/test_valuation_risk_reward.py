"""Risk/reward ratios when the price is at or below the bear case / P10.

With no modelled downside the old code returned 0 (read as "Unfavorable")
or, below bear, a huge abs()-based "Favorable" ratio. Both are now None
with a flag and plain text.
"""

import pytest

from ai_engine.tradingagents.agents.utils.valuation.scoring import (
    _calculate_probability_distribution,
    _interpret_scenarios,
)


def test_distribution_price_below_p10_has_no_ratio():
    out = _calculate_probability_distribution(
        current_price=50, bear=60, base=80, bull=100,
        sensitivity_low=54, sensitivity_high=110,
    )
    assert out["downside_risk_pct"] == pytest.approx(-8)
    assert out["upside_potential_pct"] == pytest.approx(120)
    assert out["risk_reward_ratio"] is None
    assert out["no_downside_to_p10"] is True


def test_distribution_price_exactly_at_p10_has_no_ratio():
    out = _calculate_probability_distribution(
        current_price=54, bear=60, base=80, bull=100,
        sensitivity_low=54, sensitivity_high=110,
    )
    assert out["risk_reward_ratio"] is None
    assert out["no_downside_to_p10"] is True


def test_distribution_normal_case_unchanged():
    out = _calculate_probability_distribution(
        current_price=70, bear=60, base=80, bull=100,
        sensitivity_low=54, sensitivity_high=110,
    )
    down = (70 - 54) / 70 * 100
    up = (110 - 70) / 70 * 100
    assert out["risk_reward_ratio"] == pytest.approx(up / down)
    assert "no_downside_to_p10" not in out


@pytest.mark.parametrize("price", [60, 50])
def test_scenarios_at_or_below_bear_has_no_ratio(price):
    out = _interpret_scenarios(
        current_price=price, bear=60, base=80, bull=100,
        implied_growth=None, base_growth=0.05,
    )
    assert out["asymmetry_ratio"] is None
    assert out["no_downside_to_bear"] is True
    upside = (100 - price) / price * 100
    assert (
        f"Price is at or below the bear case: no modelled downside; upside to bull {upside:.1f}%"
        in out["interpretation"]
    )
    assert "Unfavorable" not in out["interpretation"]
    assert "Favorable" not in out["interpretation"]


def test_scenarios_normal_case_unchanged():
    out = _interpret_scenarios(
        current_price=66, bear=60, base=80, bull=100,
        implied_growth=None, base_growth=0.05,
    )
    down = (66 - 60) / 66 * 100
    up = (100 - 66) / 66 * 100
    assert out["asymmetry_ratio"] == pytest.approx(up / down)
    assert "no_downside_to_bear" not in out
    assert "Favorable risk/reward with significant upside potential" in out["interpretation"]


def test_scenarios_unfavorable_still_possible_above_bear():
    out = _interpret_scenarios(
        current_price=95, bear=60, base=80, bull=100,
        implied_growth=None, base_growth=0.05,
    )
    assert out["asymmetry_ratio"] == pytest.approx(5 / 35)
    assert "Unfavorable risk/reward with limited upside" in out["interpretation"]
