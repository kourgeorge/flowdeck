"""An unknown range or section on the market overview must answer 422 (T-402).

range=1y used to be swapped for "1d" in the data layer, so it came back as one-day moves
in a normal 200; an unknown section raised a ValueError that surfaced as a bare 500.
The quote batch is faked and the cache is an in-memory store, so no real cache file is used.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from data_layer import market
from routers.data_api import router as data_router
from services import data_cache


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    monkeypatch.setattr(data_cache, "_store", data_cache._TTLStore(maxsize=128))
    calls = []

    def fake_batch(tickers, range_="1d"):
        calls.append(range_)
        return {t: {"current_price": 100.0, "daily_change": 1.0, "daily_change_percent": 1.0} for t in tickers}

    monkeypatch.setattr(market.quote_vendor, "get_quotes_batch_with_range", fake_batch)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app), calls


def test_unknown_range_is_422_without_vendor_call(setup):
    client, calls = setup
    for path, params in (
        ("/api/data/market-overview", {"range": "5y"}),
        ("/api/data/market-overview/section", {"section": "sectors", "range": "5y"}),
    ):
        r = client.get(path, params=params)
        assert r.status_code == 422, r.text
        assert "ytd" in r.text  # the error names the allowed values
    assert calls == []


def test_unknown_section_is_422_without_vendor_call(setup):
    client, calls = setup
    r = client.get("/api/data/market-overview/section", params={"section": "bogus"})
    assert r.status_code == 422, r.text
    assert "commodities" in r.text
    assert calls == []


def test_valid_values_still_200(setup):
    client, calls = setup
    r = client.get("/api/data/market-overview")
    assert r.status_code == 200, r.text
    r = client.get("/api/data/market-overview", params={"range": "6mo"})
    assert r.status_code == 200, r.text
    for section in ("indices", "sectors", "regions", "commodities"):
        r = client.get("/api/data/market-overview/section", params={"section": section, "range": "ytd"})
        assert r.status_code == 200, r.text
        assert r.json()["section"] == section
    assert "6mo" in calls and "ytd" in calls


def test_data_layer_refuses_unknown_range(setup):
    # Backstop for callers that skip the router: no silent "1d" swap.
    with pytest.raises(ValueError):
        market.MarketDataLayer().get_market_overview_section("sectors", range_="1y")
    with pytest.raises(ValueError):
        market.MarketDataLayer()._do_market_overview(6, 0, 6, 0, 6, 0, 6, 0, "1y")
