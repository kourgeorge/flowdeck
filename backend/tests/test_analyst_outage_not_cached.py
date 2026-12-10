"""A Yahoo outage on analyst recommendations / insider transactions must not be cached (T-264).

One Yahoo error used to come back as "0 analysts, no price targets" (cached 1 h) or
"no insider transactions" (cached 15 min), so the ticker page, valuation, agents and
the briefing all read an outage as "no analyst coverage" / "no insider activity".
"""

from __future__ import annotations

import pandas as pd
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from ai_engine.agent.tool import ExecutionContext
from ai_engine.agent.tools.analyst_recommendations import AnalystRecommendationsTool
from ai_engine.agent.tools.insider import INSIDER_OUTAGE_TEXT, InsiderTransactionsTool
from ai_engine.tradingagents.agents.utils import fundamental_data_tools as fdt
from ai_engine.tradingagents.datasources import info_service_client as isc
from data_layer import market
from data_layer.vendors import y_finance
from data_layer.vendors.quote import QuoteProviderUnavailable
from routers.data_api import router as data_router
from services import data_cache


class _RateLimited(Exception):
    def __init__(self):
        super().__init__("Too Many Requests. Rate limited. Try after a while.")


class _CoveredTicker:
    info = {"targetMeanPrice": 500.0, "currentPrice": 420.0, "recommendationKey": "buy"}
    recommendations = pd.DataFrame(
        [{"period": "0m", "strongBuy": 10, "buy": 20, "hold": 5, "sell": 1, "strongSell": 0}]
    )
    insider_transactions = pd.DataFrame(
        [{"Start Date": pd.Timestamp("2026-11-01"), "Insider": "JANE DOE", "Shares": 1000}]
    )

    def __init__(self, *_a, **_k):
        pass


class _EmptyYahooData:
    """Yahoo answered 200 with empty modules (T-271 double-checks an empty table this way)."""

    def get_raw_json(self, url, params=None, timeout=30):
        return {"quoteSummary": {"result": [{params["modules"]: {}}], "error": None}}


class _UncoveredTicker(_CoveredTicker):
    ticker = "ZZZZ"
    _data = _EmptyYahooData()
    info: dict = {}
    recommendations = pd.DataFrame()
    insider_transactions = pd.DataFrame()


def _flaky_yahoo(monkeypatch, good=_CoveredTicker, failures: int = 1):
    """yf.Ticker raises `failures` times, then answers with `good`."""
    calls = {"n": 0}

    def ticker(*a, **k):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise _RateLimited()
        return good(*a, **k)

    monkeypatch.setattr(y_finance.yf, "Ticker", ticker)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    return calls


@pytest.fixture
def fresh_cache(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    original = data_cache._store
    data_cache._store = data_cache._TTLStore(maxsize=128)
    data_cache.clear_cache()
    yield
    data_cache.clear_cache()
    data_cache._store = original


def test_analyst_failure_not_cached_and_retried(monkeypatch, fresh_cache):
    calls = _flaky_yahoo(monkeypatch)
    layer = market.MarketDataLayer()
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_analyst_recommendations("MSFT")
    second = layer.get_analyst_recommendations("MSFT")
    assert calls["n"] == 2
    assert second["total_analysts"] == 36
    assert second["recommendation"] == "BUY"
    assert second["price_targets"]["average"] == 500.0
    assert "error" not in second


def test_insider_failure_not_cached_and_retried(monkeypatch, fresh_cache):
    calls = _flaky_yahoo(monkeypatch)
    layer = market.MarketDataLayer()
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_insider_transactions("MSFT", 50)
    second = layer.get_insider_transactions("MSFT", 50)
    assert calls["n"] == 2
    assert second["count"] == 1
    assert "error" not in second


def test_no_coverage_is_empty_and_cached(monkeypatch, fresh_cache):
    calls = _flaky_yahoo(monkeypatch, good=_UncoveredTicker, failures=0)
    layer = market.MarketDataLayer()
    first = layer.get_analyst_recommendations("ZZZZ")
    assert first["total_analysts"] == 0 and first["recommendation"] is None
    assert "error" not in first
    assert layer.get_analyst_recommendations("ZZZZ") == first
    assert calls["n"] == 1


def test_no_insider_transactions_is_empty_and_cached(monkeypatch, fresh_cache):
    calls = _flaky_yahoo(monkeypatch, good=_UncoveredTicker, failures=0)
    layer = market.MarketDataLayer()
    first = layer.get_insider_transactions("ZZZZ", 50)
    assert first["transactions"] == [] and first["count"] == 0
    assert "error" not in first
    assert layer.get_insider_transactions("ZZZZ", 50) == first
    assert calls["n"] == 1


def test_api_gives_503_during_outage(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", False)
    _flaky_yahoo(monkeypatch, failures=10**6)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    client = TestClient(app)
    for path in (
        "/api/data/analyst-recommendations/MSFT",
        "/api/data/insider-transactions/MSFT",
    ):
        resp = client.get(path)
        assert resp.status_code == 503, (path, resp.text)
        assert resp.headers["Retry-After"] == "30"
        assert resp.json() == {"detail": "Market data provider unavailable, try again shortly"}


# --- agent tools: the backend's 503 must read as "temporarily unavailable" ---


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


def _backend_answers(monkeypatch, resp):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: resp)


def test_analyst_agent_tool_reports_outage(monkeypatch):
    _backend_answers(monkeypatch, _Resp(503, {"detail": "provider unavailable"}))
    assert fdt.get_analysts_recommendation.invoke({"ticker": "MSFT"}) == fdt.ANALYST_OUTAGE_TEXT

    result = AnalystRecommendationsTool().execute(ExecutionContext(), ticker="MSFT")
    assert result.ok is False
    assert result.error["message"] == fdt.ANALYST_OUTAGE_TEXT
    assert fdt.ANALYST_OUTAGE_TEXT in result.to_str()


def test_analyst_agent_tool_passes_real_data(monkeypatch):
    _backend_answers(monkeypatch, _Resp(200, {"ticker": "MSFT", "total_analysts": 0}))
    result = AnalystRecommendationsTool().execute(ExecutionContext(), ticker="MSFT")
    assert result.ok is True
    assert '"total_analysts": 0' in result.data


def test_insider_agent_tool_reports_outage(monkeypatch):
    _backend_answers(monkeypatch, _Resp(503, {"detail": "provider unavailable"}))
    result = InsiderTransactionsTool().execute(ExecutionContext(), ticker="MSFT")
    assert result.ok is False
    assert result.error["message"] == INSIDER_OUTAGE_TEXT
