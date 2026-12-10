"""
An analyst-data outage must add a warning to the valuation (T-270).

The analyst endpoint answering 503 used to come back as {}, so the P/E multiples
were quietly built without analyst targets: in the scout's repro the base case
moved from above the price to below it with no note.
"""
import json

import pytest
import requests

from ai_engine.tradingagents.agents.utils import fundamental_data_tools as fdt
from ai_engine.tradingagents.agents.utils import valuation_tools as vt
from ai_engine.tradingagents.agents.utils.valuation import rates as vt_rates
from ai_engine.tradingagents.datasources import info_service_client as isc


@pytest.fixture(autouse=True)
def _fixed_market_rates(monkeypatch):
    monkeypatch.setattr(vt_rates, "_fetch_market_rates", lambda: None)


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Server Error", response=self)

    def json(self):
        return self._body


def _statements():
    return {"statements": {
        "balance_sheet": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalDebt": 1_000_000_000,
             "cashAndCashEquivalents": 500_000_000},
        ], "quarterlyReports": []}},
        "cashflow": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "freeCashFlow": 500_000_000},
        ], "quarterlyReports": []}},
        "income_statement": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalRevenue": 10_000_000_000,
             "netIncome": 500_000_000},
        ]}},
    }}


def _wire(monkeypatch, analyst_resp):
    """Fake everything but the analyst call, which goes through the real HTTP client."""
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")
    monkeypatch.setattr(vt, "require_info_service", lambda: None)
    monkeypatch.setattr(vt, "get_quote", lambda ticker: {"current_price": 100.0})
    monkeypatch.setattr(vt, "get_fundamentals_via_service", lambda ticker: {
        "fundamentals": {
            "SharesOutstanding": 100_000_000,
            "EPS": 5.0,
            "TrailingPE": 20.0,
            "ForwardPE": 18.0,
            "RevenueTTM": 10_000_000_000,
            "ProfitMargin": 0.05,
        }
    })
    monkeypatch.setattr(vt, "get_financial_statements", lambda *a, **k: _statements())
    seen = []

    def fake_get(url, *a, **k):
        seen.append(url)
        assert "/api/data/analyst-recommendations/" in url
        return analyst_resp

    monkeypatch.setattr(isc.requests, "get", fake_get)
    return seen


def _value(monkeypatch, analyst_resp):
    seen = _wire(monkeypatch, analyst_resp)
    out = json.loads(vt.calculate_multi_method_valuation.invoke({"ticker": "ACME"}))
    assert seen, "analyst endpoint was not called"
    return out


def test_analyst_outage_still_values_but_warns(monkeypatch):
    out = _value(monkeypatch, _Resp(503, {"detail": "provider unavailable"}))

    assert out["valuation_available"] is True
    assert out["fair_value_base"] is not None
    assert vt.ANALYST_OUTAGE_WARNING in out["valuation_key_assumptions"]
    assert vt.ANALYST_OUTAGE_WARNING in out["warnings"]
    targets = out["inputs"]["analyst_price_targets"]
    assert targets["unavailable"] is True
    assert targets["average"] is None


def test_timeout_counts_as_outage(monkeypatch):
    _wire(monkeypatch, None)

    def timeout(*a, **k):
        raise requests.Timeout("slow")

    monkeypatch.setattr(isc.requests, "get", timeout)
    out = json.loads(vt.calculate_multi_method_valuation.invoke({"ticker": "ACME"}))
    assert out["inputs"]["analyst_price_targets"]["unavailable"] is True
    assert vt.ANALYST_OUTAGE_WARNING in out["warnings"]


def test_real_no_coverage_has_no_warning(monkeypatch):
    out = _value(monkeypatch, _Resp(200, {"ticker": "ACME", "total_analysts": 0, "price_targets": {}}))

    assert out["valuation_available"] is True
    assert vt.ANALYST_OUTAGE_WARNING not in out["valuation_key_assumptions"]
    assert "warnings" not in out or vt.ANALYST_OUTAGE_WARNING not in out["warnings"]
    assert "unavailable" not in out["inputs"]["analyst_price_targets"]


def test_404_is_no_coverage_not_outage(monkeypatch):
    out = _value(monkeypatch, _Resp(404, {"detail": "not found"}))
    assert "unavailable" not in out["inputs"]["analyst_price_targets"]
    assert vt.ANALYST_OUTAGE_WARNING not in out["valuation_key_assumptions"]


def test_real_targets_are_used(monkeypatch):
    out = _value(monkeypatch, _Resp(200, {
        "ticker": "ACME", "total_analysts": 12,
        "price_targets": {"low": 90.0, "average": 140.0, "high": 180.0},
    }))
    targets = out["inputs"]["analyst_price_targets"]
    assert targets == {"low": 90.0, "average": 140.0, "high": 180.0}
    assert vt.ANALYST_OUTAGE_WARNING not in out["valuation_key_assumptions"]


def test_client_default_still_returns_none_on_outage(monkeypatch):
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: _Resp(503, {}))
    assert isc.get_analyst_recommendations("ACME", base_url="http://info.test") is None
    with pytest.raises(isc.AnalystDataUnavailable):
        isc.get_analyst_recommendations("ACME", base_url="http://info.test", raise_on_outage=True)


def test_agent_tool_outage_and_real_data(monkeypatch):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: _Resp(503, {}))
    assert fdt.get_analysts_recommendation.invoke({"ticker": "ACME"}) == fdt.ANALYST_OUTAGE_TEXT

    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: _Resp(200, {"ticker": "ACME", "total_analysts": 3}))
    assert json.loads(fdt.get_analysts_recommendation.invoke({"ticker": "ACME"}))["total_analysts"] == 3

    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: _Resp(404, {}))
    assert "No analyst recommendation data available" in fdt.get_analysts_recommendation.invoke({"ticker": "ACME"})
