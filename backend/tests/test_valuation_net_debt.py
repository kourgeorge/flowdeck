"""
Missing debt, cash or Beta must not be silently treated as 0 / 1.1 (T-136).

Scout repro: a company with 30B debt and 1B cash, valued with and without its
balance sheet. Without it, net debt fell back to 0, the DCF fair value rose by
half, conviction went up and the output stated "debt ratio 0.0%" as fact.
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


def _statements(balance_sheet=None):
    payload = {
        "cashflow": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "freeCashFlow": 4_000_000_000},
        ], "quarterlyReports": []}},
        "income_statement": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalRevenue": 40_000_000_000,
             "netIncome": 3_000_000_000},
        ]}},
    }
    if balance_sheet is not None:
        payload["balance_sheet"] = {"data": {"annualReports": [
            dict(fiscalDateEnding="2025-12-31", **balance_sheet),
        ], "quarterlyReports": []}}
    return {"statements": payload}


_FULL_BS = {"totalDebt": 30_000_000_000, "cashAndCashEquivalents": 1_000_000_000}


def _run(fundamentals, statements):
    return vt.calculate_multi_method_valuation_data(
        ticker="DEBT",
        current_price=50.0,
        fundamentals=fundamentals,
        statements_payload=statements,
    )


def _text(result):
    return "\n".join(result["valuation_key_assumptions"])


def test_balance_sheet_net_debt_unchanged():
    result = _run(_fundamentals(), _statements(_FULL_BS))

    assert result["valuation_available"] is True
    assert result["inputs"]["net_debt"] == pytest.approx(29_000_000_000)
    assert "ESTIMATED Beta" not in _text(result)


def test_missing_balance_sheet_and_ev_does_not_use_zero_net_debt():
    with_bs = _run(_fundamentals(), _statements(_FULL_BS))
    without_bs = _run(_fundamentals(), _statements())

    assert without_bs["valuation_available"] is False
    assert "net debt" in without_bs["valuation_unavailable_reason"]
    assert without_bs["dcf"]["base"] is None
    assert without_bs["ev_ebitda"]["base"] is None
    assert without_bs["fair_value_base"] is None
    assert "debt ratio 0.0%" not in _text(without_bs)
    conviction_rank = {"UNAVAILABLE": -1, "low": 0, "medium": 1, "high": 2}
    assert conviction_rank[without_bs["valuation_conviction"]] <= conviction_rank[with_bs["valuation_conviction"]]


def test_missing_cash_only_is_not_assumed_zero():
    result = _run(_fundamentals(), _statements({"totalDebt": 30_000_000_000}))

    assert result["valuation_available"] is False
    assert result["fair_value_base"] is None


def test_missing_balance_sheet_with_enterprise_value_uses_ev_and_flags_debt():
    result = _run(
        _fundamentals(EnterpriseValue=79_000_000_000),
        _statements(),
    )

    assert result["valuation_available"] is True
    assert result["inputs"]["net_debt"] == pytest.approx(29_000_000_000)
    text = _text(result)
    assert "debt ratio 0.0%" not in text
    assert "ESTIMATED debt" in text


def test_missing_beta_is_flagged_and_lowers_data_quality():
    with_beta = _run(_fundamentals(), _statements(_FULL_BS))
    without_beta = _run(_fundamentals(Beta=None), _statements(_FULL_BS))

    assert without_beta["valuation_available"] is True
    assert "⚠️ ESTIMATED Beta" in _text(without_beta)
    assert "100% actual" in with_beta["valuation_score_breakdown"]["explanation"]
    assert "90% actual" in without_beta["valuation_score_breakdown"]["explanation"]
