"""
One valuation method alone must not read as cross-method agreement (T-192).

Scout repro: a loss-maker with no EPS, P/E or EBITDA is valued by DCF alone.
Dispersion was set to 0 because there was nothing to compare, which then
scored as "excellent convergence", "high" conviction and a score bumped 4 -> 5.
"""
import pytest

from ai_engine.tradingagents.agents.utils import valuation_tools as vt
from ai_engine.tradingagents.agents.utils.valuation import rates as vt_rates


@pytest.fixture(autouse=True)
def _fixed_market_rates(monkeypatch):
    monkeypatch.setattr(vt_rates, "_fetch_market_rates", lambda: None)


def _fundamentals(**overrides):
    base = {
        "SharesOutstanding": 1_000_000_000,
        "MarketCapitalization": 50_000_000_000,
        "EPS": 3.0,
        "TrailingPE": 16.0,
        "ForwardPE": 15.0,
        "EBITDA": 8_000_000_000,
        "EVToEBITDA": 10.0,
        "RevenueTTM": 40_000_000_000,
        "Beta": 1.2,
        "Sector": "Industrials",
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def _statements(net_income=3_000_000_000):
    return {"statements": {
        "cashflow": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "freeCashFlow": 4_000_000_000},
        ], "quarterlyReports": []}},
        "income_statement": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalRevenue": 40_000_000_000,
             "netIncome": net_income},
        ]}},
        "balance_sheet": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalDebt": 30_000_000_000,
             "cashAndCashEquivalents": 1_000_000_000},
        ], "quarterlyReports": []}},
    }}


def _run(fundamentals, statements, price):
    return vt.calculate_multi_method_valuation_data(
        ticker="ONE",
        current_price=price,
        fundamentals=fundamentals,
        statements_payload=statements,
    )


def test_dcf_only_valuation_is_low_conviction():
    result = _run(
        _fundamentals(EPS=None, TrailingPE=None, ForwardPE=None, EBITDA=None, EVToEBITDA=None),
        _statements(net_income=-500_000_000),
        45.0,
    )

    assert result["valuation_available"] is True
    assert result["valuation_conviction"] == "low"
    assert result["valuation_score"] <= 4
    breakdown = result["valuation_score_breakdown"]
    assert breakdown["method_agreement"] == 0.0
    assert "excellent convergence" not in breakdown["explanation"]
    assert "only one method, no cross-check" in breakdown["explanation"]


def test_three_method_valuation_unchanged():
    # Values recorded before the T-192 change.
    result = _run(_fundamentals(), _statements(), 50.0)

    assert result["valuation_conviction"] == "high"
    assert result["valuation_score"] == 3
    assert result["valuation_score_breakdown"]["method_agreement"] == 2.0
