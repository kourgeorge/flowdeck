from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from data_layer import market
from data_layer.market import MarketDataLayer
from services import data_cache

OVERVIEW_KEY = "market_overview:1d:6:0:6:0:6:0:6:0"
SECTION_KEY = "market_overview_section:indices:1d:15:0"


def _setup(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    monkeypatch.setattr(data_cache, "_store", data_cache._TTLStore(maxsize=512))
    state = {"price": 100.0}

    def fake_batch(tickers, range_="1d"):
        if state["price"] is None:
            return {}
        return {
            t: {"current_price": state["price"], "daily_change": 1.0, "daily_change_percent": 1.0}
            for t in tickers
        }

    monkeypatch.setattr(market.quote_vendor, "get_quotes_batch_with_range", fake_batch)
    return state


def _prices(key):
    value = data_cache._store.get(key)
    assert value is not None, key
    items = value["items"] if "items" in value else value["indices"]
    assert items
    return {item["price"] for item in items}


def test_refresh_fetches_new_quotes_instead_of_resaving_cache(monkeypatch):
    state = _setup(monkeypatch)
    layer = MarketDataLayer()

    layer.refresh_market_overview_cache()
    assert _prices(OVERVIEW_KEY) == {100.0}
    assert _prices(SECTION_KEY) == {100.0}

    state["price"] = 200.0
    layer.refresh_market_overview_cache()
    assert _prices(OVERVIEW_KEY) == {200.0}
    assert _prices(SECTION_KEY) == {200.0}


def test_refresh_keeps_old_entry_when_vendor_returns_nothing(monkeypatch):
    state = _setup(monkeypatch)
    layer = MarketDataLayer()

    layer.refresh_market_overview_cache()
    state["price"] = None
    layer.refresh_market_overview_cache()

    assert _prices(OVERVIEW_KEY) == {100.0}
    assert _prices(SECTION_KEY) == {100.0}
