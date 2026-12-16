"""A Yahoo outage on the company profile / extended info must not be cached (T-275).

Both Yahoo clients swallowed a ConnectionError and returned "name = ticker, sector N/A"
(cached 24h) or all-None extended metrics (cached 1h), so the company page, share page,
Polymarket search and sector grouping showed fake defaults for the rest of the day.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
import yahooquery
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from data_layer import market
from data_layer.vendors import y_finance
from data_layer.vendors import yfinance_fundamentals as yff
from data_layer.vendors.y_finance import FundamentalsProviderUnavailable
from routers import polymarket as polymarket_router
from routers import share as share_router
from routers.data_api import router as data_router
from services import data_cache


def _down(*_a, **_k):
    raise ConnectionError("Failed to establish a new connection")


class _YQNoSector:
    """yahooquery answered: a real company whose profile has no sector."""

    def __init__(self, symbols, *a, **k):
        self.symbols = symbols

    def get_modules(self, modules):
        return {s: {"price": {"longName": "Foo Holdings Inc"}, "quoteType": {"quoteType": "EQUITY"}}
                for s in self.symbols}


class _YFUp:
    info = {"longName": "Microsoft Corporation", "sector": "Technology", "marketCap": 3e12}

    def __init__(self, *_a, **_k):
        pass

    def history(self, period="3mo"):
        raise ConnectionError("history down too")


def _yahoo_down(monkeypatch):
    """Both clients raise; returns a counter of yahooquery + yfinance attempts."""
    calls = {"yq": 0, "yf": 0}

    def yq(*a, **k):
        calls["yq"] += 1
        _down()

    def yf(*a, **k):
        calls["yf"] += 1
        _down()

    monkeypatch.setattr(yahooquery, "Ticker", yq)
    monkeypatch.setattr(y_finance.yf, "Ticker", yf)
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


def test_outage_raises_and_is_not_cached(monkeypatch, fresh_cache):
    calls = _yahoo_down(monkeypatch)
    layer = market.MarketDataLayer()
    for _ in range(2):
        with pytest.raises(FundamentalsProviderUnavailable):
            layer.get_company_info("MSFT")
    assert calls == {"yq": 2, "yf": 2}  # second call tried again

    # Yahoo comes back: the next call gets the real profile.
    monkeypatch.setattr(y_finance.yf, "Ticker", _YFUp)
    assert layer.get_company_info("MSFT")["sector"] == "Technology"


def test_extended_info_outage_raises_and_is_not_cached(monkeypatch, fresh_cache):
    calls = _yahoo_down(monkeypatch)
    layer = market.MarketDataLayer()
    with pytest.raises(FundamentalsProviderUnavailable):
        layer.get_extended_info("MSFT")
    monkeypatch.setattr(y_finance.yf, "Ticker", _YFUp)
    ext = layer.get_extended_info("MSFT")
    assert ext["market_cap"] == 3e12 and ext["average_volume"] is None
    assert calls["yf"] == 1


def test_batch_leaves_failed_tickers_out_and_uncached(monkeypatch, fresh_cache):
    calls = _yahoo_down(monkeypatch)
    layer = market.MarketDataLayer()
    assert layer.get_company_info_batch(["MSFT", "AAPL"]) == {}
    assert layer.get_company_info_batch(["MSFT"]) == {}
    assert calls["yf"] == 3


def test_real_profile_missing_sector_is_na_and_cached(monkeypatch, fresh_cache):
    calls = {"n": 0}

    def yq(symbols, *a, **k):
        calls["n"] += 1
        return _YQNoSector(symbols)

    monkeypatch.setattr(yahooquery, "Ticker", yq)
    monkeypatch.setattr(y_finance.yf, "Ticker", _down)
    layer = market.MarketDataLayer()
    first = layer.get_company_info("FOO")
    assert first["name"] == "Foo Holdings Inc"
    assert first["sector"] == "N/A" and first["industry"] == "N/A"
    assert layer.get_company_info("FOO") == first
    assert calls["n"] == 1


def test_api_answers_503_during_outage(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", False)
    _yahoo_down(monkeypatch)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    client = TestClient(app)
    for path in ("/api/data/company/MSFT", "/api/data/extended-info/MSFT"):
        resp = client.get(path)
        assert resp.status_code == 503, (path, resp.text)
        assert resp.headers["Retry-After"] == "30"


def test_share_page_still_answers_during_outage(monkeypatch, fresh_cache):
    _yahoo_down(monkeypatch)
    layer = market.MarketDataLayer()
    gw = SimpleNamespace(
        get_reports_with_scores=lambda *a, **k: {"summary": {"content": "ok"}},
        get_company_info=layer.get_company_info,
    )
    monkeypatch.setattr(share_router, "get_data_gateway", lambda: gw)
    ex = SimpleNamespace(id=7, subject_id="msft", created_at=datetime(2026, 12, 10))
    out = share_router._resolve_ticker(None, ex)
    assert out["ticker"] == "MSFT" and out["company_name"] is None
    assert out["reports"] == {"summary": {"content": "ok"}}


def test_polymarket_company_lookup_falls_back_during_outage(monkeypatch, fresh_cache):
    _yahoo_down(monkeypatch)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(polymarket_router, "get_data_gateway", lambda: layer)
    monkeypatch.setattr(y_finance, "get_company_officers", lambda t: {"officers": []})
    assert asyncio.run(polymarket_router._fetch_company_info("MSFT")) is None


# _ticker_info is the one place the "outage vs unknown ticker" rule lives (T-497); the five
# info readers above only map its answer to their own empty shape.


class _Info:
    def __init__(self, info):
        self._info = info

    def __call__(self, *_a, **_k):
        return SimpleNamespace(info=self._info)


def test_ticker_info_returns_ticker_and_info(monkeypatch):
    monkeypatch.setattr(yff, "_get_yf_session", lambda: None)
    monkeypatch.setattr(yff.yf, "Ticker", _Info({"longName": "Microsoft"}))
    t, info = yff._ticker_info("msft", "company profile")
    assert info == {"longName": "Microsoft"} and t.info is info


def test_ticker_info_not_found_and_non_dict_are_empty(monkeypatch):
    monkeypatch.setattr(yff, "_get_yf_session", lambda: None)

    def not_found(*_a, **_k):
        raise RuntimeError("HTTP Error 404: Not Found")

    monkeypatch.setattr(yff.yf, "Ticker", not_found)
    assert yff._ticker_info("NOPE", "fund info") == (None, None)
    monkeypatch.setattr(yff.yf, "Ticker", _Info(None))
    assert yff._ticker_info("NOPE", "fund info") == (None, None)


def test_ticker_info_outage_raises_with_what(monkeypatch):
    monkeypatch.setattr(yff, "_get_yf_session", lambda: None)
    monkeypatch.setattr(yff.yf, "Ticker", _down)
    with pytest.raises(FundamentalsProviderUnavailable, match="company officers unavailable for MSFT"):
        yff._ticker_info("msft", "company officers")
