"""A Yahoo outage on price history must answer 503 and not be cached (T-272).

yfinance's history() defaults to raise_errors=False, so a failed chart request came back as
an empty table. get_YFin_data_online turned that into "No data found for symbol ...", the
data layer cached it for 15 min, /api/data/ticker-data answered 200, and the chat tools
reported it ok=True: agents read an outage as "this stock has no price history".
"""

from __future__ import annotations

import pytest
import requests
import yfinance.cache
import yfinance.data
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from ai_engine.agent.tool import ExecutionContext
from ai_engine.agent.tools.market_data import HistoricalPricesTool, StockDataTool
from ai_engine.tradingagents.agents.utils import core_stock_tools as cst
from ai_engine.tradingagents.datasources import info_service_client as isc
from data_layer import market
from routers.data_api import router as data_router
from services import data_cache


class _NoTzCache:
    """Keep yfinance's on-disk timezone cache out of the test."""

    def lookup(self, _ticker):
        return None

    def store(self, _ticker, _tz):
        pass


class _YahooResp:
    def __init__(self, body, status=200):
        self.status_code = status
        self._body = body
        self.text = "{}"

    def json(self):
        return self._body


# Yahoo answered, but there are no prices in the range (delisted, no trading days).
_EMPTY_CHART = {
    "chart": {
        "result": [{"meta": {"exchangeTimezoneName": "America/New_York"}, "indicators": {"quote": [{}]}}],
        "error": None,
    }
}


def _yahoo(monkeypatch, answer):
    """Route every yfinance HTTP call through `answer(url, params)`; count the calls."""
    calls = {"n": 0}

    def get(self, url, params=None, timeout=30):
        calls["n"] += 1
        return answer(url, params)

    monkeypatch.setattr(yfinance.data.YfData, "get", get)
    monkeypatch.setattr(yfinance.cache, "get_tz_cache", lambda: _NoTzCache())
    # No Alpha Vantage fallback, so the yfinance answer is the only one.
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)
    return calls


def _down(url, params):
    raise ConnectionError("Failed to connect to query2.finance.yahoo.com")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    original = data_cache._store
    data_cache._store = data_cache._TTLStore(maxsize=128)
    data_cache.clear_cache()
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    yield TestClient(app)
    data_cache.clear_cache()
    data_cache._store = original


_PARAMS = {"start_date": "2026-11-01", "end_date": "2026-11-30"}


def test_outage_answers_503_and_is_not_cached(monkeypatch, client):
    calls = _yahoo(monkeypatch, _down)
    resp = client.get("/api/data/ticker-data/AAPL", params=_PARAMS)
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "30"
    assert resp.json() == {"detail": "Market data provider unavailable, try again shortly"}

    first_calls = calls["n"]
    assert first_calls >= 1
    resp = client.get("/api/data/ticker-data/AAPL", params=_PARAMS)
    assert resp.status_code == 503
    assert calls["n"] > first_calls  # tried Yahoo again: the failure was not cached


def test_yahoo_5xx_answers_503(monkeypatch, client):
    _yahoo(monkeypatch, lambda url, params: _YahooResp({"status_code": 500}, status=500))
    resp = client.get("/api/data/ticker-data/AAPL", params=_PARAMS)
    assert resp.status_code == 503, resp.text


def test_empty_history_is_no_data_and_cached(monkeypatch, client):
    calls = _yahoo(monkeypatch, lambda url, params: _YahooResp(_EMPTY_CHART))
    resp = client.get("/api/data/ticker-data/ZZZZ", params=_PARAMS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"].startswith("No data found for symbol 'ZZZZ'")

    first_calls = calls["n"]
    again = client.get("/api/data/ticker-data/ZZZZ", params=_PARAMS)
    assert again.json() == resp.json()
    assert calls["n"] == first_calls  # served from cache


# --- agent and chat tools: the backend's 503 must read as "temporarily unavailable" ---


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


def test_chat_tools_report_outage(monkeypatch):
    _backend_answers(monkeypatch, _Resp(503, {"detail": "Market data provider unavailable, try again shortly"}))

    result = HistoricalPricesTool().execute(
        ExecutionContext(), ticker="AAPL", start_date="2025-01-01", end_date="2025-06-01"
    )
    assert result.ok is False
    assert result.error["message"] == cst.PRICE_HISTORY_OUTAGE_TEXT

    result = StockDataTool().execute(ExecutionContext(), ticker="AAPL")
    assert result.ok is False
    assert result.error["message"] == cst.PRICE_HISTORY_OUTAGE_TEXT

    agent_text = cst.get_ticker_data.invoke({"symbol": "AAPL", "start_date": "2025-01-01", "end_date": "2025-06-01"})
    assert agent_text == cst.PRICE_HISTORY_OUTAGE_TEXT


def test_chat_tool_passes_real_data(monkeypatch):
    _backend_answers(monkeypatch, _Resp(200, {"ticker": "AAPL", "data": "Date,Close\n2025-01-02,243.85"}))
    result = HistoricalPricesTool().execute(
        ExecutionContext(), ticker="AAPL", start_date="2025-01-01", end_date="2025-06-01"
    )
    assert result.ok is True
    assert "2025-01-02,243.85" in result.data
