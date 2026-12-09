"""A Yahoo outage must answer 503, not 404 "Ticker not found" (T-203)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import yahooquery
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
import routers.tickers as tickers_module
from data_layer.market import MarketDataLayer
from data_layer.vendors import quote as quote_vendor
from routers.data_api import router as data_router
from routers.tickers import router as tickers_router

app = FastAPI()
app.include_router(data_router)
app.include_router(tickers_router)

NOT_FOUND = "Ticker 'AAPL' not found. Check the symbol and try again."
UNAVAILABLE = "Market data provider unavailable, try again shortly"


class _HTTP404(Exception):
    def __init__(self):
        super().__init__("HTTP Error 404: Not Found")
        self.response = MagicMock(status_code=404)


def _raise(exc):
    def f(*_a, **_k):
        raise exc
    return f


class _EmptyYf:
    """yfinance answered, but there is no price."""
    info: dict = {}
    fast_info: dict = {}

    def __init__(self, *_a, **_k):
        pass


class _EmptyYq:
    """yahooquery answered, but Yahoo knows no such symbol."""

    def __init__(self, ticker, *_a, **_k):
        self.ticker = ticker

    def get_modules(self, _mods):
        return {self.ticker: "Quote not found for ticker symbol: " + self.ticker}

    def history(self, **_k):
        return {self.ticker: "No data found"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", False)
    monkeypatch.setattr(quote_vendor, "get_yf_session", lambda: None)
    layer = MarketDataLayer()
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    return TestClient(app)


def _providers(monkeypatch, yf_ticker, yq_ticker):
    monkeypatch.setattr(quote_vendor.yf, "Ticker", yf_ticker)
    monkeypatch.setattr(yahooquery, "Ticker", yq_ticker)


def test_both_providers_down_gives_503(client, monkeypatch):
    _providers(monkeypatch, _raise(ConnectionError("down")), _raise(ConnectionError("down")))
    for path in ("/api/data/quote/AAPL", "/api/data/fundamentals/AAPL"):
        resp = client.get(path)
        assert resp.status_code == 503, (path, resp.text)
        assert resp.json() == {"detail": UNAVAILABLE}


def test_provider_answers_without_price_gives_404(client, monkeypatch):
    _providers(monkeypatch, _EmptyYf, _EmptyYq)
    resp = client.get("/api/data/quote/AAPL")
    assert resp.status_code == 404
    assert resp.json() == {"detail": NOT_FOUND}


def test_yahoo_http_404_gives_404(client, monkeypatch):
    _providers(monkeypatch, _raise(_HTTP404()), _raise(_HTTP404()))
    resp = client.get("/api/data/quote/AAPL")
    assert resp.status_code == 404
    assert resp.json() == {"detail": NOT_FOUND}
    resp = client.get("/api/data/fundamentals/AAPL")
    assert resp.status_code == 404


def test_one_provider_down_other_says_not_found_gives_404(client, monkeypatch):
    _providers(monkeypatch, _raise(ConnectionError("down")), _EmptyYq)
    assert client.get("/api/data/quote/AAPL").status_code == 404


def test_widgets_still_answer_during_outage(monkeypatch):
    gw = MagicMock()
    gw.get_quotes_batch.return_value = {}
    gw.get_quote.side_effect = quote_vendor.QuoteProviderUnavailable("down")
    gw.get_company_info_batch.return_value = {"AAPL": {"name": "Apple Inc."}}
    gw.get_latest_widget_data_for_tickers.return_value = {}
    monkeypatch.setattr(tickers_module, "get_data_gateway", lambda: gw)

    resp = TestClient(app).get(
        "/api/tickers/widgets", params={"tickers": "AAPL", "include_events": "false"}
    )
    assert resp.status_code == 200, resp.text
    widget = resp.json()["widgets"][0]
    assert widget["daily_change"] is None
    assert widget["market_status"] == "UNKNOWN"


def test_ticker_page_gives_503_during_outage(monkeypatch):
    gw = MagicMock()
    gw.get_quote.side_effect = quote_vendor.QuoteProviderUnavailable("down")
    monkeypatch.setattr(tickers_module, "get_data_gateway", lambda: gw)
    with pytest.raises(Exception) as exc:
        tickers_module._get_ticker_page_sync("AAPL")
    assert getattr(exc.value, "status_code", None) == 503
