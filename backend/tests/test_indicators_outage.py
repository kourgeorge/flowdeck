"""A Yahoo outage on indicators must raise and answer 503, not a cached blank table (T-281).

With yf.download empty, get_stock_stats_indicators_window fell back to a per-day path that
turned each failure into "", so the market analyst got "## rsi values ... 2026-12-10: " with
no numbers, cached for 15 min, and Alpha Vantage was never tried because nothing raised.
"""

from __future__ import annotations

import pandas as pd
import pytest
import requests
import yfinance as yf
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from ai_engine.tradingagents.agents.utils import technical_indicators_tools as tools
from ai_engine.tradingagents.datasources import info_service_client as client_mod
from data_layer import market
from data_layer.vendors import interface
from data_layer.vendors.quote import QuoteProviderUnavailable
from routers.data_api import router as data_router
from services import data_cache

CURR_DATE = "2026-12-10"


class _RawStore(data_cache._TTLStore):
    """In-memory store that, like the SQLite one, can hand back an expired value."""

    def __init__(self, maxsize):
        super().__init__(maxsize)
        self._raw = {}

    def set(self, key, value, ttl_seconds):
        self._raw[key] = value
        super().set(key, value, ttl_seconds)

    def get_raw(self, key):
        return self._raw.get(key)

    def clear(self):
        self._raw.clear()
        super().clear()


def _ohlcv_csv() -> str:
    dates = pd.bdate_range(end=CURR_DATE, periods=80)
    close = [100.0 + i * 0.5 + (i % 3) for i in range(len(dates))]
    frame = pd.DataFrame({
        "Date": dates,
        "Open": close,
        "High": [c + 1 for c in close],
        "Low": [c - 1 for c in close],
        "Close": close,
        "Volume": [1_000_000] * len(dates),
    })
    return frame.to_csv(index=False)


@pytest.fixture
def downloads(monkeypatch):
    calls = {"n": 0}

    def empty_download(*_a, **_k):
        calls["n"] += 1
        return pd.DataFrame()

    monkeypatch.setattr(yf, "download", empty_download)
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)
    return calls


@pytest.fixture
def layer(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    original = data_cache._store
    data_cache._store = _RawStore(maxsize=128)
    data_cache.clear_cache()
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    yield layer
    data_cache.clear_cache()
    data_cache._store = original


@pytest.fixture
def client(monkeypatch, layer):
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


def test_outage_raises_and_is_not_cached(downloads, layer):
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_indicators("AAPL", "rsi", CURR_DATE, 5)
    assert downloads["n"] == 1  # no per-day re-downloads
    assert data_cache._store._data == {}

    with pytest.raises(QuoteProviderUnavailable):
        layer.get_indicators("AAPL", "rsi", CURR_DATE, 5)
    assert downloads["n"] == 2  # tried again: the failure was not cached


def test_route_answers_503_with_retry_after(downloads, client):
    resp = client.get("/api/data/indicators/AAPL", params={"indicator": "rsi", "curr_date": CURR_DATE})
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "30"
    assert resp.json() == {"detail": "Market data provider unavailable, try again shortly"}


def test_cached_raw_ohlcv_still_answers(downloads, client):
    # Expired entry: get() misses, the download is empty, and the raw fallback is used.
    data_cache._store.set("vendor_ohlcv:AAPL", _ohlcv_csv(), -1)
    resp = client.get(
        "/api/data/indicators/AAPL",
        params={"indicator": "rsi", "curr_date": CURR_DATE, "look_back_days": 5},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    line = next(l for l in body.splitlines() if l.startswith(f"{CURR_DATE}: "))
    float(line.split(": ", 1)[1])  # a real number, not blank


def test_per_day_fallback_still_returns_values(downloads, layer, monkeypatch):
    # The bulk maths failing (not the prices) must still fall back to the per-day path,
    # which now loads the same frame through _load_ohlcv_frame (T-310).
    from data_layer.vendors import y_finance

    def broken_bulk(*_a, **_k):
        raise ValueError("bulk maths broke")

    monkeypatch.setattr(y_finance, "_get_stock_stats_bulk", broken_bulk)
    data_cache._store.set("vendor_ohlcv:AAPL", _ohlcv_csv(), -1)
    out = y_finance.get_stock_stats_indicators_window("AAPL", "rsi", CURR_DATE, 3)
    line = next(l for l in out.splitlines() if l.startswith(f"{CURR_DATE}: "))
    float(line.split(": ", 1)[1])  # a real number from the per-day path


def test_per_day_path_raises_on_outage(downloads, layer):
    from data_layer.vendors import y_finance

    with pytest.raises(QuoteProviderUnavailable):
        y_finance.get_stockstats_indicator("AAPL", "rsi", CURR_DATE)


def test_alpha_vantage_is_tried_when_a_key_is_set(downloads, layer, monkeypatch):
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-key")
    monkeypatch.setitem(
        interface.VENDOR_METHODS["get_indicators"], "alpha_vantage",
        lambda *a, **k: "## rsi values from Alpha Vantage\n2026-12-10: 55.1\n",
    )
    out = layer.get_indicators("AAPL", "rsi", CURR_DATE, 5)
    assert "55.1" in out


def test_alpha_vantage_error_string_is_not_an_answer(downloads, layer, monkeypatch):
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-key")
    monkeypatch.setitem(
        interface.VENDOR_METHODS["get_indicators"], "alpha_vantage",
        lambda *a, **k: "Error retrieving rsi data: boom",
    )
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_indicators("AAPL", "rsi", CURR_DATE, 5)
    assert data_cache._store._data == {}


def test_agent_tool_returns_outage_text_on_503(monkeypatch):
    def fake_get(*_a, **_k):
        resp = requests.Response()
        resp.status_code = 503
        raise requests.HTTPError("503 Service Unavailable", response=resp)

    monkeypatch.setattr(client_mod, "_get", fake_get)
    monkeypatch.setattr(client_mod, "_get_info_service_base_url", lambda: "http://backend.invalid")
    monkeypatch.setattr(tools, "require_info_service", lambda: None)
    out = tools.get_indicators.invoke(
        {"symbol": "AAPL", "indicator": "rsi", "curr_date": CURR_DATE, "look_back_days": 5}
    )
    assert out == client_mod.INDICATORS_UNAVAILABLE_TEXT
    assert "don't infer" in out.lower() or "do not infer" in out.lower()
