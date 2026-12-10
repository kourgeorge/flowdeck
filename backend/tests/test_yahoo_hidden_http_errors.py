"""yfinance hides Yahoo HTTP errors behind an empty table; those must not be cached (T-271).

yfinance 0.2.63's Quote._fetch and Holders._fetch_and_parse catch curl_cffi's HTTPError and
return an empty DataFrame, so a Yahoo 500 reached y_finance.py as "0 analysts" / "no insider
transactions" and market.py cached it. These tests use the real yf.Ticker and make only
YfData.get_raw_json (yfinance's HTTP layer) raise or answer, so no network is touched.
"""

from __future__ import annotations

import pytest
from curl_cffi.requests.exceptions import HTTPError
from yfinance.data import YfData

import config
from data_layer import market
from data_layer.vendors import y_finance
from data_layer.vendors.quote import QuoteProviderUnavailable
from services import data_cache


class _Resp:
    def __init__(self, status: int):
        self.status_code = status


def _yahoo(monkeypatch, answer):
    """Route every yfinance HTTP request to `answer(modules)`; count the calls."""
    calls = {"n": 0}

    def get_raw_json(self, url, params=None, timeout=30):
        calls["n"] += 1
        return answer((params or {}).get("modules", ""))

    monkeypatch.setattr(YfData, "get_raw_json", get_raw_json)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    return calls


def _http_error(status: int):
    def answer(_modules):
        raise HTTPError(f"HTTP Error {status}: ", response=_Resp(status))

    return answer


_EMPTY_MODULES = {"recommendationTrend": {"trend": [], "maxAge": 86400}, "insiderTransactions": {"transactions": [], "maxAge": 1}}


def _empty(modules):
    return {"quoteSummary": {"result": [{m: _EMPTY_MODULES.get(m, {}) for m in modules.split(",")}], "error": None}}


def _modules_absent(_modules):
    return {"quoteSummary": {"result": [{}], "error": None}}


@pytest.fixture
def fresh_cache(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    original = data_cache._store
    data_cache._store = data_cache._TTLStore(maxsize=128)
    data_cache.clear_cache()
    yield
    data_cache.clear_cache()
    data_cache._store = original


@pytest.mark.parametrize("status", [500, 429, 401])
def test_analyst_hidden_http_error_raises_and_is_not_cached(monkeypatch, fresh_cache, status):
    calls = _yahoo(monkeypatch, _http_error(status))
    layer = market.MarketDataLayer()
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_analyst_recommendations("MSFT")
    first = calls["n"]
    assert first >= 1
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_analyst_recommendations("MSFT")
    assert calls["n"] > first  # nothing was cached: Yahoo was asked again


@pytest.mark.parametrize("status", [500, 429, 401])
def test_insider_hidden_http_error_raises_and_is_not_cached(monkeypatch, fresh_cache, status):
    calls = _yahoo(monkeypatch, _http_error(status))
    layer = market.MarketDataLayer()
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_insider_transactions("MSFT", 50)
    first = calls["n"]
    assert first >= 1
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_insider_transactions("MSFT", 50)
    assert calls["n"] > first


def test_404_is_still_not_found(monkeypatch, fresh_cache):
    _yahoo(monkeypatch, _http_error(404))
    assert y_finance.get_analyst_recommendations("ZZZZ")["total_analysts"] == 0
    assert y_finance.get_insider_transactions_app_format("ZZZZ")["transactions"] == []


@pytest.mark.parametrize("answer", [_empty, _modules_absent])
def test_real_empty_answer_is_cached_as_no_coverage(monkeypatch, fresh_cache, answer):
    calls = _yahoo(monkeypatch, answer)
    layer = market.MarketDataLayer()
    first = layer.get_analyst_recommendations("ZZZZ")
    assert first["total_analysts"] == 0 and first["recommendation"] is None
    insider = layer.get_insider_transactions("ZZZZ", 50)
    assert insider["transactions"] == [] and insider["count"] == 0
    n = calls["n"]
    assert layer.get_analyst_recommendations("ZZZZ") == first
    assert layer.get_insider_transactions("ZZZZ", 50) == insider
    assert calls["n"] == n  # both served from cache


def test_200_with_error_body_is_an_outage(monkeypatch, fresh_cache):
    _yahoo(monkeypatch, lambda _m: {"quoteSummary": {"result": None, "error": {"code": "Internal Server Error"}}})
    with pytest.raises(QuoteProviderUnavailable):
        y_finance.get_analyst_recommendations("MSFT")
    with pytest.raises(QuoteProviderUnavailable):
        y_finance.get_insider_transactions_app_format("MSFT")
