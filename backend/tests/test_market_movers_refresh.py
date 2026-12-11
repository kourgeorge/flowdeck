from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from data_layer import market
from data_layer.market import MarketDataLayer
from data_layer.vendors import yahoo_query
from data_layer.vendors.quote import QuoteProviderUnavailable
from services import data_cache

KEYS = ("market_movers:8", "market_movers:16", "market_movers:24")


def _movers(gainer, loser, active):
    row = lambda s: {"symbol": s, "regularMarketPrice": 10.0}  # noqa: E731
    return {"gainers": [row(gainer)], "losers": [row(loser)], "most_active": [row(active)]}


def _setup(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    monkeypatch.setattr(data_cache, "_store", data_cache._TTLStore(maxsize=512))
    state = {"answer": _movers("NVDA", "INTC", "AAPL")}

    def fake_movers(count=8):
        answer = state["answer"]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(market.yahoo_query, "get_daily_market_movers", fake_movers)
    return state


def _symbols(key):
    value = data_cache._store.get(key)
    assert value is not None, key
    return tuple(value[k][0]["symbol"] if value[k] else None for k in ("gainers", "losers", "most_active"))


def test_outage_keeps_cached_movers(monkeypatch):
    state = _setup(monkeypatch)
    layer = MarketDataLayer()
    layer.refresh_market_movers_cache()
    for key in KEYS:
        assert _symbols(key) == ("NVDA", "INTC", "AAPL")

    state["answer"] = yahoo_query._provider_unavailable("market movers", "screener", TimeoutError("down"))
    layer.refresh_market_movers_cache()
    for key in KEYS:
        assert _symbols(key) == ("NVDA", "INTC", "AAPL")


def test_real_new_movers_replace_cache(monkeypatch):
    state = _setup(monkeypatch)
    layer = MarketDataLayer()
    layer.refresh_market_movers_cache()

    state["answer"] = _movers("TSLA", "META", "AMD")
    layer.refresh_market_movers_cache()
    for key in KEYS:
        assert _symbols(key) == ("TSLA", "META", "AMD")


def test_all_empty_lists_are_not_saved(monkeypatch):
    state = _setup(monkeypatch)
    layer = MarketDataLayer()
    layer.refresh_market_movers_cache()

    state["answer"] = {"gainers": [], "losers": [], "most_active": []}
    layer.refresh_market_movers_cache()
    for key in KEYS:
        assert _symbols(key) == ("NVDA", "INTC", "AAPL")


def test_all_empty_lists_not_saved_when_nothing_cached(monkeypatch):
    state = _setup(monkeypatch)
    state["answer"] = {"gainers": [], "losers": [], "most_active": []}
    MarketDataLayer().refresh_market_movers_cache()
    for key in KEYS:
        assert data_cache._store.get(key) is None


def _fake_yahooquery(monkeypatch, get_screeners):
    class Screener:
        def get_screeners(self, ids, count=8):
            return get_screeners(ids, count)

    monkeypatch.setitem(sys.modules, "yahooquery", types.SimpleNamespace(Screener=Screener))


def test_vendor_raises_on_screener_error(monkeypatch):
    def boom(ids, count):
        raise ConnectionError("Yahoo down")

    _fake_yahooquery(monkeypatch, boom)
    with pytest.raises(QuoteProviderUnavailable):
        yahoo_query.get_daily_market_movers(8)


def test_vendor_raises_on_non_dict_answer(monkeypatch):
    _fake_yahooquery(monkeypatch, lambda ids, count: "Invalid Crumb")
    with pytest.raises(QuoteProviderUnavailable):
        yahoo_query.get_daily_market_movers(8)


def test_on_request_outage_is_not_cached(monkeypatch):
    state = _setup(monkeypatch)
    state["answer"] = yahoo_query._provider_unavailable("market movers", "screener", TimeoutError("down"))
    layer = MarketDataLayer()
    # The outage now reaches the route (which answers 503), and nothing is cached.
    with pytest.raises(QuoteProviderUnavailable):
        layer.get_daily_market_movers(8)
    assert data_cache._store.get("market_movers:8") is None

    state["answer"] = {"gainers": [], "losers": [], "most_active": []}
    layer.get_daily_market_movers(8)
    assert data_cache._store.get("market_movers:8") is None

    state["answer"] = _movers("NVDA", "INTC", "AAPL")
    assert layer.get_daily_market_movers(8)["gainers"][0]["symbol"] == "NVDA"
    assert _symbols("market_movers:8") == ("NVDA", "INTC", "AAPL")
