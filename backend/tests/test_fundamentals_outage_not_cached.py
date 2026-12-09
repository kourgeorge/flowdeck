"""A Yahoo outage on fundamentals/statements/charts must not be cached for 24h (T-211).

One timeout or rate limit used to be stored as "no fundamentals" or "error" statements,
so every analysis of that ticker for the rest of the day had no fundamentals and
valuation refused to compute.
"""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from data_layer import market
from data_layer.vendors import y_finance
from data_layer.vendors.quote import QuoteProviderUnavailable
from routers.data_api import router as data_router
from services import data_cache

INFO = {"sharesOutstanding": 1000, "marketCap": 5_000_000, "sector": "Technology", "quoteType": "EQUITY"}


class _RateLimited(Exception):
    def __init__(self):
        super().__init__("Too Many Requests. Rate limited. Try after a while.")


def _cashflow() -> pd.DataFrame:
    return pd.DataFrame(
        {pd.Timestamp("2025-09-30"): [100.0, -20.0]},
        index=["Operating Cash Flow", "Capital Expenditure"],
    )


class _FakeTicker:
    info = INFO

    def __init__(self, *_a, **_k):
        pass

    balance_sheet = quarterly_balance_sheet = pd.DataFrame()
    income_stmt = quarterly_income_stmt = pd.DataFrame()
    quarterly_cashflow = pd.DataFrame()

    @property
    def cashflow(self):
        return _cashflow()


def _flaky_yahoo(monkeypatch, good=_FakeTicker, failures: int = 1):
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


def test_fundamentals_failure_not_cached_and_retried(monkeypatch, fresh_cache):
    calls = _flaky_yahoo(monkeypatch)
    layer = market.MarketDataLayer()
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_fundamentals("MSFT")
    second = layer.get_fundamentals("MSFT")
    assert calls["n"] == 2
    assert second["fundamentals"]["SharesOutstanding"] == 1000
    assert "error" not in second


def test_statements_failure_not_cached_and_retried(monkeypatch, fresh_cache):
    calls = _flaky_yahoo(monkeypatch)
    layer = market.MarketDataLayer()
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_financial_statements("AAPL", "cashflow", "annual")
    second = layer.get_financial_statements("AAPL", "cashflow", "annual")
    assert calls["n"] == 2
    cf = second["statements"]["cashflow"]
    assert cf["format"] == "json"
    assert cf["data"]["annualReports"][0]["operatingCashFlow"] == 100


def test_charts_failure_not_cached_and_retried(monkeypatch, fresh_cache):
    calls = _flaky_yahoo(monkeypatch)
    layer = market.MarketDataLayer()
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_financial_charts("AAPL", "annual")
    layer.get_financial_charts("AAPL", "annual")
    assert calls["n"] == 2


def test_api_fundamentals_gives_503_during_outage(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", False)
    _flaky_yahoo(monkeypatch, failures=10**6)
    layer = market.MarketDataLayer()
    # The quote check passes (only the fundamentals fetch fails), as in a rate limit
    # that hits the second Yahoo call of the request.
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    client = TestClient(app)
    for path in (
        "/api/data/fundamentals/MSFT",
        "/api/data/financial-statements/MSFT?statement_type=cashflow&freq=annual",
        "/api/data/financial-charts/MSFT",
    ):
        resp = client.get(path)
        assert resp.status_code == 503, (path, resp.text)
        assert resp.headers["Retry-After"] == "30"
        assert resp.json() == {"detail": "Market data provider unavailable, try again shortly"}


def test_real_empty_info_is_empty_and_cached(monkeypatch, fresh_cache):
    class _EmptyTicker(_FakeTicker):
        info: dict = {}

    calls = _flaky_yahoo(monkeypatch, good=_EmptyTicker, failures=0)
    layer = market.MarketDataLayer()
    assert layer.get_fundamentals("ZZZZ")["fundamentals"] == {}
    assert layer.get_fundamentals("ZZZZ")["fundamentals"] == {}
    assert calls["n"] == 1
    # The agent-facing string wrapper still reports real emptiness as "no data".
    assert "No fundamental data found" in y_finance.get_fundamentals("ZZZZ")


def test_yahoo_404_stays_not_found(monkeypatch):
    class _HTTP404(Exception):
        def __init__(self):
            super().__init__("HTTP Error 404: Not Found")

    def boom(*_a, **_k):
        raise _HTTP404()

    monkeypatch.setattr(y_finance.yf, "Ticker", boom)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    assert y_finance.get_fundamentals_core("ZZZZ") == {}
    fs = y_finance.get_financial_statements("ZZZZ", "cashflow", "annual")
    assert fs["statements"]["cashflow"]["format"] == "error"


def test_string_wrapper_does_not_call_outage_no_data(monkeypatch):
    _flaky_yahoo(monkeypatch, failures=10**6)
    out = y_finance.get_fundamentals("MSFT")
    assert "No fundamental data found" not in out
