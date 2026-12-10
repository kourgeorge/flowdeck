"""T-262: a statements outage must refuse or say so, not value from fallback guesses.

Before this, calculate_multi_method_valuation turned an outage into {} and the
calculator built a full fair value from revenue x margin estimates, labelled
"no reported FCF". requests.get is monkeypatched; no network.
"""

import json

import pytest
import requests

from ai_engine.tradingagents.agents.utils import valuation_tools as vt
from ai_engine.tradingagents.datasources import info_service_client as isc

FUNDAMENTALS = {
    "ticker": "ACME",
    "date": "2026-12-10",
    "fundamentals": {
        "SharesOutstanding": 1_000_000_000,
        "MarketCapitalization": 150_000_000_000,
        "EnterpriseValue": 160_000_000_000,
        "RevenueTTM": 50_000_000_000,
        "ProfitMargin": 0.2,
        "OperatingMarginTTM": 0.25,
        "EBITDA": 15_000_000_000,
        "EPS": 10.0,
        "DilutedEpsTTM": 10.0,
        "PERatio": 15.0,
        "ForwardPE": 14.0,
        "Beta": 1.1,
        "Sector": "Technology",
        "Industry": "Software",
        "QuarterlyRevenueGrowthYOY": 0.08,
        "QuarterlyEarningsGrowthYOY": 0.1,
    },
}


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self._body


def _http_503():
    return _Resp(503, {"detail": "provider unavailable"})


def _timeout():
    raise requests.Timeout("read timed out")


def _empty_statements():
    return _Resp(200, {"ticker": "ACME", "statements": {}})


OUTAGES = {"http_503": _http_503, "timeout": _timeout}


@pytest.fixture(autouse=True)
def _service_url(monkeypatch):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")


def _route(monkeypatch, statements_answer):
    def fake_get(url, params=None, timeout=None, **kwargs):
        if "/financial-statements/" in url:
            return statements_answer()
        if "/fundamentals/" in url:
            return _Resp(200, FUNDAMENTALS)
        if "/quote/" in url:
            return _Resp(200, {"ticker": "ACME", "current_price": 150.0})
        return _Resp(404, {"detail": "not found"})

    monkeypatch.setattr(isc.requests, "get", fake_get)


@pytest.mark.parametrize("outage", list(OUTAGES))
def test_multi_method_refuses_on_outage(monkeypatch, outage):
    _route(monkeypatch, OUTAGES[outage])

    def _must_not_run(**kwargs):
        raise AssertionError("calculator must not run on a statements outage")

    monkeypatch.setattr(vt, "calculate_multi_method_valuation_data", _must_not_run)
    result = json.loads(vt.calculate_multi_method_valuation.invoke({"ticker": "ACME"}))
    assert result["valuation_available"] is False
    assert result["valuation_unavailable_reason"] == (
        "financial statements could not be loaded right now (data provider unavailable)"
    )
    assert result["fair_value_base"] is None
    assert result["current_price"] == 150.0


@pytest.mark.parametrize("outage", list(OUTAGES))
@pytest.mark.parametrize("tool", [vt.get_dcf_inputs, vt.get_wacc_inputs, vt.get_growth_estimates])
def test_helper_tools_report_outage(monkeypatch, outage, tool):
    _route(monkeypatch, OUTAGES[outage])
    result = json.loads(tool.invoke({"ticker": "ACME"}))
    assert result["error"] == vt.STATEMENTS_OUTAGE_ERROR
    assert "could not be loaded right now" in result["error"]
    assert "do not treat the statement data as missing" in result["error"]


def test_empty_statements_still_value_from_fundamentals(monkeypatch):
    _route(monkeypatch, _empty_statements)
    result = json.loads(vt.calculate_multi_method_valuation.invoke({"ticker": "ACME"}))
    assert result["valuation_available"] is True
    assert result["fair_value_base"] is not None


@pytest.mark.parametrize("tool", [vt.get_dcf_inputs, vt.get_wacc_inputs, vt.get_growth_estimates])
def test_empty_statements_helpers_keep_todays_behaviour(monkeypatch, tool):
    _route(monkeypatch, _empty_statements)
    result = json.loads(tool.invoke({"ticker": "ACME"}))
    assert result.get("error") != vt.STATEMENTS_OUTAGE_ERROR
