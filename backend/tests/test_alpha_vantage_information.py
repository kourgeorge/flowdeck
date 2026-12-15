"""Alpha Vantage's JSON "Information"/"Note" replies are failures, not price data (T-438).

During a Yahoo outage price history falls back to Alpha Vantage's TIME_SERIES_DAILY_ADJUSTED,
which is paid-only and answers a free key with {"Information": "...premium endpoint..."}.
_make_api_request only raised when that text mentioned "rate limit" or "api key", so the
message came back as if it were CSV, /api/data/ticker-data answered 200 with it and the data
layer cached it for 15 minutes.
"""

from __future__ import annotations

import json

import pytest
import yfinance.cache
import yfinance.data
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from data_layer import market
from data_layer.vendors import alpha_vantage_common
from routers.data_api import router as data_router
from services import data_cache


class _NoTzCache:
    def lookup(self, _ticker):
        return None

    def store(self, _ticker, _tz):
        pass


class _AVResp:
    def __init__(self, text):
        self.status_code = 200
        self.text = text

    def raise_for_status(self):
        pass


_PREMIUM = json.dumps({
    "Information": "Thank you for using Alpha Vantage! This is a premium endpoint. You may "
                   "subscribe to any of the premium plans at https://www.alphavantage.co/premium/ "
                   "to instantly unlock all premium endpoints",
})
_NOTE = json.dumps({
    "Note": "Thank you for using Alpha Vantage! Our standard API call frequency is 5 calls per "
            "minute and 500 calls per day.",
})
_CSV = (
    "timestamp,open,high,low,close,adjusted_close,volume,dividend_amount,split_coefficient\n"
    "2026-11-03,101.0,103.0,100.0,102.0,102.0,1000,0.0,1.0\n"
    "2026-11-02,100.0,102.0,99.0,101.0,101.0,900,0.0,1.0\n"
)

_PARAMS = {"start_date": "2026-11-01", "end_date": "2026-11-30"}


def _setup(monkeypatch, av_body):
    """Yahoo is down; Alpha Vantage (with a key set) answers `av_body`. Counts AV calls."""

    def yahoo_down(self, url, params=None, timeout=30):
        raise ConnectionError("Failed to connect to query2.finance.yahoo.com")

    monkeypatch.setattr(yfinance.data.YfData, "get", yahoo_down)
    monkeypatch.setattr(yfinance.cache, "get_tz_cache", lambda: _NoTzCache())
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "demo-key")

    calls = {"n": 0}

    def av_get(url, params=None, timeout=None):
        calls["n"] += 1
        return _AVResp(av_body)

    monkeypatch.setattr(alpha_vantage_common.requests, "get", av_get)
    return calls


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


def _assert_503_and_not_cached(client, calls):
    resp = client.get("/api/data/ticker-data/AAPL", params=_PARAMS)
    assert resp.status_code == 503, resp.text
    assert resp.json() == {"detail": "Market data provider unavailable, try again shortly"}
    first = calls["n"]
    assert first >= 1

    again = client.get("/api/data/ticker-data/AAPL", params=_PARAMS)
    assert again.status_code == 503
    assert calls["n"] > first  # asked Alpha Vantage again: nothing was cached


def test_premium_endpoint_information_is_503_and_not_cached(monkeypatch, client):
    calls = _setup(monkeypatch, _PREMIUM)
    _assert_503_and_not_cached(client, calls)


def test_note_reply_is_503_and_not_cached(monkeypatch, client):
    calls = _setup(monkeypatch, _NOTE)
    _assert_503_and_not_cached(client, calls)


def test_error_message_reply_raises(monkeypatch):
    # Called directly: a bad symbol answers "Error Message" with HTTP 200.
    body = json.dumps({"Error Message": "Invalid API call."})
    monkeypatch.setattr(alpha_vantage_common.requests, "get", lambda *a, **k: _AVResp(body))
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "demo-key")
    with pytest.raises(alpha_vantage_common.AlphaVantageError, match="Error Message"):
        alpha_vantage_common._make_api_request("TIME_SERIES_DAILY_ADJUSTED", {"symbol": "ZZZZ"})


def test_real_csv_reply_still_works(monkeypatch, client):
    calls = _setup(monkeypatch, _CSV)
    resp = client.get("/api/data/ticker-data/AAPL", params=_PARAMS)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert "2026-11-03" in data and "102.0" in data

    first = calls["n"]
    again = client.get("/api/data/ticker-data/AAPL", params=_PARAMS)
    assert again.json() == resp.json()
    assert calls["n"] == first  # real data is cached
