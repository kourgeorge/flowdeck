"""A Yahoo outage on fund info / company officers must answer 503, not be cached (T-279).

Both yfinance calls swallowed every error into an empty answer that market.py cached
for 24h and the API served as 200: ETF pages showed an empty fund box, the officers
list vanished and the Polymarket keyword model lost current executives for a day.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from data_layer import market
from data_layer.vendors import y_finance
from routers import polymarket as polymarket_router
from routers.data_api import router as data_router
from services import data_cache

PATHS = ("/api/data/fund-info/SPY", "/api/data/company-officers/AAPL")


class _NotFound(Exception):
    def __init__(self):
        super().__init__("HTTP Error 404: Not Found")


def _ticker_raising(exc_factory, calls):
    def make(*_a, **_k):
        calls["n"] += 1
        raise exc_factory()
    return make


class _InfoRaises:
    """yf.Ticker builds fine; reading .info fails, like a dropped connection does."""

    def __init__(self, exc_factory, calls):
        self._exc_factory = exc_factory
        self._calls = calls

    @property
    def info(self):
        self._calls["n"] += 1
        raise self._exc_factory()


class _FundNoFundsData:
    info = {"totalAssets": 5e11, "category": "Large Blend", "expenseRatio": 0.0009}

    def __init__(self, *_a, **_k):
        pass

    @property
    def funds_data(self):
        raise ConnectionError("funds_data down")


@pytest.fixture
def fresh_cache(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    original = data_cache._store
    data_cache._store = data_cache._TTLStore(maxsize=128)
    data_cache.clear_cache()
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    yield
    data_cache.clear_cache()
    data_cache._store = original


def _client(monkeypatch):
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


@pytest.mark.parametrize("on_info", [False, True])
def test_outage_answers_503_and_is_not_cached(monkeypatch, fresh_cache, on_info):
    calls = {"n": 0}
    down = lambda: ConnectionError("Failed to establish a new connection")  # noqa: E731
    if on_info:
        monkeypatch.setattr(y_finance.yf, "Ticker", lambda *a, **k: _InfoRaises(down, calls))
    else:
        monkeypatch.setattr(y_finance.yf, "Ticker", _ticker_raising(down, calls))
    client = _client(monkeypatch)
    for path in PATHS:
        for _ in range(2):
            resp = client.get(path)
            assert resp.status_code == 503, (path, resp.text)
            assert resp.headers["Retry-After"] == "30"
    assert calls["n"] == 4  # every call went back to Yahoo; nothing came from cache


def test_yahoo_404_is_empty_200(monkeypatch, fresh_cache):
    calls = {"n": 0}
    monkeypatch.setattr(y_finance.yf, "Ticker", _ticker_raising(_NotFound, calls))
    client = _client(monkeypatch)
    fund = client.get(PATHS[0])
    assert fund.status_code == 200
    body = fund.json()
    assert body["ticker"] == "SPY"
    assert all(v is None for k, v in body.items() if k != "ticker")
    officers = client.get(PATHS[1])
    assert officers.status_code == 200
    assert officers.json() == {"ticker": "AAPL", "officers": [], "count": 0}


def test_fund_without_funds_data_keeps_info_and_is_cached(monkeypatch, fresh_cache):
    built = {"n": 0}

    def make(*a, **k):
        built["n"] += 1
        return _FundNoFundsData()

    monkeypatch.setattr(y_finance.yf, "Ticker", make)
    layer = market.MarketDataLayer()
    first = layer.get_fund_info("SPY")
    assert first["totalAssets"] == 5e11 and first["expenseRatio"] == 0.0009
    assert first["top_holdings"] is None and first["description"] is None
    assert layer.get_fund_info("SPY") == first
    assert built["n"] == 1


def test_polymarket_lookup_goes_on_without_officers(monkeypatch, fresh_cache):
    calls = {"n": 0}
    monkeypatch.setattr(
        y_finance.yf, "Ticker",
        _ticker_raising(lambda: ConnectionError("down"), calls),
    )

    class _Gateway:
        def get_company_info(self, ticker):
            return {"name": "Apple Inc.", "sector": "Technology"}

    monkeypatch.setattr(polymarket_router, "get_data_gateway", lambda: _Gateway())
    out = asyncio.run(polymarket_router._fetch_company_info("AAPL"))
    assert out == {"name": "Apple Inc.", "sector": "Technology"}
    assert "officers" not in out
    asyncio.run(polymarket_router._fetch_company_info("AAPL"))
    assert calls["n"] == 2  # not cached: the next request asks Yahoo again
