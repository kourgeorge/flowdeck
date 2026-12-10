"""
get_wacc_inputs must not present missing debt/cash as 0 or a missing Beta as
fact (T-148, follow-up to T-136).

Scout repro: no balance sheet and no Beta gave {"beta": 1.0, "total_debt": 0.0,
"net_debt": 0.0} and a WACC of 9.70% with no warning at all.
"""
import json

import pytest

from ai_engine.tradingagents.agents.utils import valuation_tools as vt


_FULL_BS = {"totalDebt": "30000000000", "cashAndCashEquivalents": "1000000000"}


def _install(monkeypatch, fundamentals, balance_sheet=None):
    income = [{
        "fiscalDateEnding": "2025-12-31",
        "incomeBeforeTax": "4000000000",
        "incomeTaxExpense": "840000000",
        "interestExpense": "1500000000",
    }]

    def fake_statements(ticker, statement_type, freq, **_kw):
        if statement_type == "income_statement":
            return {"statements": {"income_statement": {"data": {"annualReports": income}}}}
        if statement_type == "balance_sheet" and balance_sheet is not None:
            return {"statements": {"balance_sheet": {"data": {
                "annualReports": [dict(fiscalDateEnding="2025-12-31", **balance_sheet)],
            }}}}
        return None

    payload = {"ticker": "DEBT", "date": "2026-01-02", "fundamentals": fundamentals}
    monkeypatch.setattr(vt, "require_info_service", lambda: None)
    monkeypatch.setattr(vt, "get_fundamentals_via_service", lambda t: json.dumps(payload))
    monkeypatch.setattr(vt, "get_financial_statements", fake_statements)
    monkeypatch.setattr(vt, "_get_market_rates_with_sources", lambda: (0.04, "FRED", 0.05, "derived_from_vix"))


def _run():
    return json.loads(vt.get_wacc_inputs.invoke({"ticker": "DEBT"}))


def _warnings(result):
    return "\n".join(result.get("warnings", []))


def test_balance_sheet_numbers_unchanged(monkeypatch):
    _install(monkeypatch, {"MarketCapitalization": 50_000_000_000, "Beta": 1.2}, _FULL_BS)
    result = _run()

    inputs = result["wacc_inputs"]
    assert inputs["total_debt"] == pytest.approx(30_000_000_000)
    assert inputs["net_debt"] == pytest.approx(29_000_000_000)
    cost_of_equity = 0.04 + 1.2 * 0.05
    expected = (50 / 79) * cost_of_equity + (29 / 79) * 0.05 * (1 - 0.21)
    assert result["raw_values"]["wacc"] == pytest.approx(expected)
    assert "ESTIMATED" not in _warnings(result)
    assert "UNKNOWN debt" not in _warnings(result)


def test_no_balance_sheet_and_no_ev_does_not_use_zero_debt(monkeypatch):
    _install(monkeypatch, {"MarketCapitalization": 50_000_000_000})
    result = _run()

    inputs = result["wacc_inputs"]
    assert inputs["total_debt"] is None
    assert inputs["net_debt"] is None
    assert result["raw_values"]["wacc"] is None
    assert "net debt unknown" in result["calculated_wacc"]
    assert "UNKNOWN debt" in _warnings(result)


def test_no_balance_sheet_uses_ev_minus_market_cap_flagged_estimated(monkeypatch):
    _install(monkeypatch, {
        "MarketCapitalization": 50_000_000_000,
        "EnterpriseValue": 79_000_000_000,
        "Beta": 1.2,
    })
    result = _run()

    inputs = result["wacc_inputs"]
    assert inputs["net_debt"] == pytest.approx(29_000_000_000)
    assert inputs["total_debt"] == pytest.approx(29_000_000_000)
    assert result["raw_values"]["wacc"] is not None
    assert "ESTIMATED debt" in _warnings(result)


def test_missing_beta_is_flagged(monkeypatch):
    _install(monkeypatch, {"MarketCapitalization": 50_000_000_000}, _FULL_BS)
    result = _run()

    assert result["wacc_inputs"]["beta"] == 1.0
    assert "ESTIMATED Beta" in _warnings(result)
