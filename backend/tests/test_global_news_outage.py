"""/api/data/global-news: every news source failing is a retryable 503, a bad curr_date a 422 (T-308).

Before, both came back as a bare 500: _route ended in a plain RuntimeError because the news
sources raise ValueError / RuntimeError / YahooNewsError rather than QuoteProviderUnavailable,
and a date like "2026-13-45" was handed to every source, which each failed to parse it.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from data_layer import market
from data_layer.vendors import interface, yahoo_news
from data_layer.vendors.yahoo_news import YahooNewsError
from routers.data_api import router as data_router

CURR_DATE = "2026-12-11"


@pytest.fixture
def calls():
    return []


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", False)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


def _set_sources(monkeypatch, sources):
    monkeypatch.setitem(interface.VENDOR_METHODS, "get_global_news", sources)


def _failing_sources(calls):
    def yahoo(*_a, **_k):
        calls.append("yfinance")
        raise YahooNewsError("Yahoo Finance search unavailable")

    def serpapi(*_a, **_k):
        calls.append("serpapi")
        raise ValueError("SERPAPI_API_KEY not set")

    def google(*_a, **_k):
        calls.append("google")
        raise RuntimeError("Google News fetch failed")

    return {"yfinance": yahoo, "serpapi": serpapi, "google": google}


def test_all_sources_failing_is_503_with_retry_after(monkeypatch, client, calls):
    _set_sources(monkeypatch, _failing_sources(calls))
    resp = client.get("/api/data/global-news", params={"curr_date": CURR_DATE})
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "30"
    assert resp.json() == {"detail": "Global news is temporarily unavailable, try again shortly"}
    assert set(calls) == {"yfinance", "serpapi", "google"}


def test_all_failed_error_is_still_a_runtime_error(monkeypatch, calls):
    # Direct gateway callers that already catch RuntimeError keep working.
    _set_sources(monkeypatch, _failing_sources(calls))
    with pytest.raises(RuntimeError):
        interface.get_global_news(CURR_DATE, 7, 10)


def test_other_methods_keep_the_plain_runtime_error(monkeypatch):
    # Only global news becomes "provider down"; other all-failed methods are not turned into 503s.
    def broken(*_a, **_k):
        raise ValueError("boom")

    monkeypatch.setitem(interface.VENDOR_METHODS, "get_ticker_data", {"yfinance": broken})
    with pytest.raises(RuntimeError) as exc:
        interface._route("get_ticker_data", "AAPL", "2026-12-01", "2026-12-11")
    assert not isinstance(exc.value, interface.NewsProviderUnavailable)


@pytest.mark.parametrize("bad", ["2026-13-45", "yesterday", "2026-1-5"])
def test_bad_curr_date_is_422_and_no_source_called(monkeypatch, client, calls, bad):
    _set_sources(monkeypatch, _failing_sources(calls))
    resp = client.get("/api/data/global-news", params={"curr_date": bad})
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "curr_date must be YYYY-MM-DD"}
    assert calls == []


def test_working_source_is_200(monkeypatch, client):
    _set_sources(monkeypatch, {"yfinance": lambda *_a, **_k: "## Global News\n### Fed holds rates"})
    resp = client.get("/api/data/global-news", params={"curr_date": CURR_DATE})
    assert resp.status_code == 200, resp.text
    assert "Fed holds rates" in resp.json()["data"]


def test_source_with_no_articles_is_200_empty(monkeypatch, client):
    # Yahoo answered, just with nothing: that is "no news", not an outage.
    monkeypatch.setattr(yahoo_news, "search_news", lambda *_a, **_k: [])
    _set_sources(monkeypatch, {"yfinance": yahoo_news.get_global_news_yahoo})
    resp = client.get("/api/data/global-news", params={"curr_date": CURR_DATE})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert "No recent articles matched" in data
    assert "###" not in data  # no article entries


def test_openapi_lists_the_503_and_422(client):
    op = client.app.openapi()["paths"]["/api/data/global-news"]["get"]
    assert op["responses"]["503"]["content"]["application/json"]["example"] == {
        "detail": "Global news is temporarily unavailable, try again shortly"
    }
    assert "422" in op["responses"]
