"""
_cagr must not invent growth around losses (T-510).

It used to keep only positive years and measure oldest-kept to newest-kept, so
a loss in the newest or oldest year was dropped and a loss in a middle year
shortened the span: [-50, 30, 20, 10] (newest first) gave +73%/yr. A company
that had just swung to a 5B loss got a DCF base of 102 vs 45 for a steady one.
"""
import pytest

from ai_engine.tradingagents.agents.utils import valuation_tools as vt
from ai_engine.tradingagents.agents.utils.valuation import rates as vt_rates
from ai_engine.tradingagents.agents.utils.valuation.statements import _cagr


def _reports(values, key="netIncome"):
    """values are newest first, like _statement_reports output."""
    return [
        {"fiscalDateEnding": f"{2025 - i}-12-31", key: v}
        for i, v in enumerate(values)
    ]


def test_loss_in_newest_year_gives_none():
    assert _cagr(_reports([-50, 30, 20, 10]), "netIncome") is None


def test_loss_in_oldest_year_gives_none():
    assert _cagr(_reports([40, 20, -10]), "netIncome") is None


def test_zero_or_missing_end_gives_none():
    assert _cagr(_reports([0, 20, 10]), "netIncome") is None
    assert _cagr(_reports([None, 20, 10]), "netIncome") is None
    assert _cagr(_reports([40, 20, None]), "netIncome") is None


def test_loss_in_middle_years_keeps_full_span():
    # 10 -> 40 over 3 years, not over 1 year (+300%).
    result = _cagr(_reports([40, -5, -3, 10]), "netIncome")
    assert result == pytest.approx(4 ** (1 / 3) - 1)
    assert result == pytest.approx(0.587, abs=1e-3)


def test_all_positive_unchanged():
    assert _cagr(_reports([133.1, 121, 110, 100]), "totalRevenue") is None  # wrong key
    assert _cagr(_reports([133.1, 121, 110, 100], "totalRevenue"), "totalRevenue") == pytest.approx(0.1)
    assert _cagr(_reports([20, 10]), "netIncome") == pytest.approx(1.0)
    assert _cagr(_reports([90, 100]), "netIncome") == pytest.approx(-0.1)


def test_too_few_years_gives_none():
    assert _cagr(_reports([10]), "netIncome") is None
    assert _cagr([], "netIncome") is None


@pytest.fixture
def _fixed_market_rates(monkeypatch):
    monkeypatch.setattr(vt_rates, "_fetch_market_rates", lambda: None)


def _statements(net_incomes):
    income = [
        {"fiscalDateEnding": f"{2025 - i}-12-31", "totalRevenue": 40_000_000_000,
         "netIncome": ni}
        for i, ni in enumerate(net_incomes)
    ]
    return {"statements": {
        "cashflow": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "freeCashFlow": 4_000_000_000},
        ], "quarterlyReports": []}},
        "income_statement": {"data": {"annualReports": income}},
        "balance_sheet": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalDebt": 10_000_000_000,
             "cashAndCashEquivalents": 1_000_000_000},
        ], "quarterlyReports": []}},
    }}


def _fundamentals():
    return {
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


def test_loss_swing_company_does_not_get_higher_dcf(_fixed_market_rates):
    def run(net_incomes):
        return vt.calculate_multi_method_valuation_data(
            ticker="SWING",
            current_price=50.0,
            fundamentals=_fundamentals(),
            statements_payload=_statements(net_incomes),
        )

    steady = run([3e9, 3e9, 3e9, 3e9])
    swing = run([-5e9, 3e9, 2e9, 1e9])

    assert steady["valuation_available"] is True
    assert swing["valuation_available"] is True
    assert swing["dcf"]["base"] <= steady["dcf"]["base"]
