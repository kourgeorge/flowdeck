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


# --- T-206: every provider-down 503 says when to retry, and agents are told about it ---

def test_quote_503_carries_retry_after(client, monkeypatch):
    _providers(monkeypatch, _raise(ConnectionError("down")), _raise(ConnectionError("down")))
    resp = client.get("/api/data/quote/AAPL")
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "30"


def test_ticker_page_503_carries_retry_after(monkeypatch):
    gw = MagicMock()
    gw.get_quote.side_effect = quote_vendor.QuoteProviderUnavailable("down")
    monkeypatch.setattr(tickers_module, "get_data_gateway", lambda: gw)
    with pytest.raises(Exception) as exc:
        tickers_module._get_ticker_page_sync("AAPL")
    assert exc.value.headers == {"Retry-After": "30"}


def test_quote_provider_unavailable_error_is_503_with_retry_after():
    # The one builder data_api, tickers and analyses all raise (T-210).
    from api_docs import QUOTE_PROVIDER_UNAVAILABLE_DETAIL, quote_provider_unavailable_error

    err = quote_provider_unavailable_error()
    assert err.status_code == 503
    assert err.detail == QUOTE_PROVIDER_UNAVAILABLE_DETAIL
    assert err.headers == {"Retry-After": "30"}


def _start_client(monkeypatch, quote_effect):
    from types import SimpleNamespace

    import app_services
    import database
    from auth import get_current_user
    from routers import analyses

    service = MagicMock()
    service.get_running_analysis_run_id.return_value = None
    gateway = MagicMock()
    gateway.get_quote.side_effect = quote_effect
    deduct = MagicMock(return_value=(True, 1))
    monkeypatch.setattr(app_services, "get_analysis_service", lambda: service)
    monkeypatch.setattr(analyses, "get_data_gateway", lambda: gateway)
    monkeypatch.setattr(analyses.token_service, "deduct_for_analysis", deduct)
    start_app = FastAPI()
    start_app.include_router(analyses.router)
    start_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="t@example.com")
    start_app.dependency_overrides[database.get_db] = lambda: None
    return TestClient(start_app), service, deduct


def test_start_during_outage_is_503_with_retry_after_and_charges_nothing(monkeypatch):
    client, service, deduct = _start_client(
        monkeypatch, quote_vendor.QuoteProviderUnavailable("down")
    )
    resp = client.post("/api/analyses/start", json={"ticker": "AAPL"})
    assert resp.status_code == 503, resp.text
    assert resp.json() == {"detail": UNAVAILABLE}
    assert resp.headers["Retry-After"] == "30"
    deduct.assert_not_called()
    service.start_analysis.assert_not_called()


def test_start_unknown_ticker_is_404_and_charges_nothing(monkeypatch):
    client, service, deduct = _start_client(monkeypatch, lambda _t: None)
    resp = client.post("/api/analyses/start", json={"ticker": "ZZZZ"})
    assert resp.status_code == 404, resp.text
    assert "Retry-After" not in resp.headers
    deduct.assert_not_called()
    service.start_analysis.assert_not_called()


def test_openapi_start_503_mentions_provider(monkeypatch):
    client, _, _ = _start_client(monkeypatch, lambda _t: None)
    schema = client.app.openapi()
    description = schema["paths"]["/api/analyses/start"]["post"]["responses"]["503"]["description"]
    assert "provider" in description
    assert "queue" in description


def test_skill_md_tells_agents_about_provider_503():
    from pathlib import Path

    from api_docs import QUOTE_PROVIDER_UNAVAILABLE_DETAIL

    skill = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
    assert QUOTE_PROVIDER_UNAVAILABLE_DETAIL in skill
