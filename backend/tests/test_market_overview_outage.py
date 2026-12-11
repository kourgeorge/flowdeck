"""A Yahoo outage on the market overview must answer 503, not an all-blank overview cached for 10 minutes (T-290).

The quote batch gives None for every symbol when Yahoo is down. The request path used to
cache that, and the keys the refresher never refills (the API default, the Regional Map's
limit 100) stayed blank after Yahoo came back. The quote batch and the cache are faked here.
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

# The API defaults (6/10/8/12) and the Regional Map's section limit: never refilled by the refresher.
OVERVIEW_KEY = "market_overview:1d:6:0:10:0:8:0:12:0"
SECTION_KEY = "market_overview_section:regions:1d:100:0"


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    monkeypatch.setattr(data_cache, "_store", data_cache._TTLStore(maxsize=128))
    state = {"mode": "none", "calls": 0}

    def fake_batch(tickers, range_="1d"):
        state["calls"] += 1
        if state["mode"] == "none":
            return {t: None for t in tickers}
        if state["mode"] == "one":
            first, *rest = tickers
            out = {t: None for t in rest}
            out[first] = {"current_price": 50.0, "daily_change": 1.0, "daily_change_percent": 2.0}
            return out
        return {t: {"current_price": 100.0, "daily_change": 1.0, "daily_change_percent": 1.0} for t in tickers}

    monkeypatch.setattr(market.quote_vendor, "get_quotes_batch_with_range", fake_batch)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    state["client"] = TestClient(app)
    return state


def _overview(client):
    return client.get("/api/data/market-overview")


def _section(client):
    return client.get("/api/data/market-overview/section", params={"section": "regions", "limit": 100})


def _all_prices(body):
    items = body["items"] if "items" in body else [i for k in ("indices", "sectors", "international", "commodities") for i in body[k]]
    return [i["price"] for i in items]


def test_overview_outage_is_503_and_not_cached(setup):
    client = setup["client"]

    for get, key in ((_overview, OVERVIEW_KEY), (_section, SECTION_KEY)):
        r = get(client)
        assert r.status_code == 503, r.text
        assert r.headers.get("Retry-After")
        assert r.json()["detail"] == "Market data provider unavailable, try again shortly"
        assert data_cache._store.get(key) is None

    setup["mode"] = "all"
    calls = setup["calls"]
    for get in (_overview, _section):
        r = get(client)
        assert r.status_code == 200, r.text
        assert set(_all_prices(r.json())) == {100.0}
    assert setup["calls"] > calls  # the vendor was asked again, not a cached blank


def test_partly_priced_overview_is_200_and_cached(setup):
    client = setup["client"]
    setup["mode"] = "one"

    for get, key in ((_overview, OVERVIEW_KEY), (_section, SECTION_KEY)):
        r = get(client)
        assert r.status_code == 200, r.text
        prices = _all_prices(r.json())
        assert 50.0 in prices and None in prices
        assert data_cache._store.get(key) is not None

    # Served from the cache: Yahoo going down now does not change the answer.
    setup["mode"] = "none"
    assert _overview(client).status_code == 200
    assert _section(client).status_code == 200


def test_page_past_the_end_is_not_an_outage(setup):
    r = setup["client"].get("/api/data/market-overview/section", params={"section": "indices", "offset": 1000})
    assert r.status_code == 200
    assert r.json()["items"] == []
