"""Bounds on _calculate_terminal_growth.

Replaces the old print-only backend/test_terminal_growth.py table. A terminal
growth rate near WACC blows up the Gordon-growth terminal value, so the caps
matter more than the exact per-sector numbers.
"""

from __future__ import annotations

import pytest

from ai_engine.tradingagents.agents.utils.valuation.rates import _calculate_terminal_growth

SECTORS = [
    None,
    "Unknown Sector",
    "Utilities",
    "Consumer Staples",
    "Industrials",
    "Materials",
    "Financials",
    "Real Estate",
    "Energy",
    "Healthcare",
    "Consumer Discretionary",
    "Technology",
    "Communication Services",
]

# (is_high_growth, revenue_growth): mature, flagged high-growth but below the
# 20% trigger, missing growth, and a real high-growth case that gets the premium.
STAGES = [(False, 0.05), (True, 0.15), (True, None), (True, 0.35), (False, 0.50)]


@pytest.mark.parametrize("sector", SECTORS)
@pytest.mark.parametrize("is_high_growth,revenue_growth", STAGES)
def test_scenarios_stay_within_bounds(sector, is_high_growth, revenue_growth):
    g = _calculate_terminal_growth(sector, is_high_growth, revenue_growth)
    assert g["base"] <= 0.040
    assert g["bear"] >= 0.015
    assert g["bull"] <= 0.045
    assert g["bear"] <= g["base"] <= g["bull"]


def test_high_growth_tech_is_capped_at_four_percent():
    # Technology (3.5%) + 0.5% high-growth premium lands exactly on the cap.
    g = _calculate_terminal_growth("Technology", True, 0.35)
    assert g["base"] == pytest.approx(0.040)
    assert g["bull"] <= 0.045


def test_utilities_below_technology():
    utilities = _calculate_terminal_growth("Utilities", False, 0.03)
    technology = _calculate_terminal_growth("Technology", False, 0.08)
    assert utilities["base"] < technology["base"]
