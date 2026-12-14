"""T-406: /markets/trending must filter by category and rank by recent volume.

Before the fix the category was never sent to Polymarket and the vendor
fetched the newest events, so every category (and any made-up one) got the
same list.
"""
import asyncio
import inspect

import httpx
import pytest
from fastapi import FastAPI

from auth import get_current_user_optional
from backend.data_layer.vendors import polymarket_vendor
from backend.services.polymarket_service import PolymarketService
from routers import polymarket as polymarket_router


def _event(title, volume24hr):
    return {
        "title": title,
        "slug": title.lower(),
        "volume24hr": volume24hr,
        "markets": [
            {
                "id": title,
                "question": f"{title}?",
                "volume": 1_000_000,
                "liquidity": 100_000,
                "volume24hr": volume24hr,
                "active": True,
                "closed": False,
                "outcomes": '["Yes", "No"]',
                "outcomePrices": '["0.6", "0.4"]',
            }
        ],
    }


def _record_requests(monkeypatch, events=None):
    calls = []

    def fake_make_request(url, params=None, timeout=None):
        calls.append((url, dict(params or {})))
        return list(events or [])

    monkeypatch.setattr(polymarket_vendor, "_make_request", fake_make_request)
    return calls


def _get(monkeypatch, path):
    service = PolymarketService()
    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: service)
    app = FastAPI()
    app.include_router(polymarket_router.router)
    app.dependency_overrides[get_current_user_optional] = lambda: None

    async def call():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(call())


@pytest.mark.parametrize(
    "category, tag",
    [("finance", "finance"), ("crypto", "crypto"), ("politics", "politics"), ("economics", "economy")],
)
def test_each_category_sends_its_own_tag_and_volume_order(monkeypatch, category, tag):
    calls = _record_requests(monkeypatch)
    response = _get(monkeypatch, f"/api/polymarket/markets/trending?category={category}")

    assert response.status_code == 200
    assert len(calls) == 1
    url, params = calls[0]
    assert url.endswith("/events")
    assert params["tag_slug"] == tag
    assert params["order"] == "volume24hr"
    assert params["ascending"] == "false"


def test_categories_do_not_share_one_request(monkeypatch):
    calls = _record_requests(monkeypatch)
    for category in ("finance", "crypto", "politics", "economics"):
        _get(monkeypatch, f"/api/polymarket/markets/trending?category={category}")
    assert len({params["tag_slug"] for _, params in calls}) == 4


def test_unknown_category_is_422_without_asking_polymarket(monkeypatch):
    calls = _record_requests(monkeypatch)
    response = _get(monkeypatch, "/api/polymarket/markets/trending?category=nonsense")
    assert response.status_code == 422
    assert calls == []


def test_markets_come_back_ranked_by_24h_volume(monkeypatch):
    _record_requests(monkeypatch, [_event("Quiet", 10), _event("Busy", 5_000), _event("Middle", 300)])
    response = _get(monkeypatch, "/api/polymarket/markets/trending?category=crypto")
    assert response.status_code == 200
    assert [m["question"] for m in response.json()] == ["Busy?", "Middle?", "Quiet?"]


@pytest.mark.parametrize("window, field", [("24h", "volume24hr"), ("7d", "volume1wk"), ("30d", "volume1mo")])
def test_time_window_picks_the_volume_field(monkeypatch, window, field):
    calls = _record_requests(monkeypatch)
    polymarket_vendor.get_trending_markets(category="politics", time_window=window)
    assert calls[0][1]["order"] == field


def test_vendor_refuses_unknown_category_and_window(monkeypatch):
    calls = _record_requests(monkeypatch)
    with pytest.raises(ValueError):
        polymarket_vendor.get_trending_markets(category="nonsense")
    with pytest.raises(ValueError):
        polymarket_vendor.get_trending_markets(category="crypto", time_window="1y")
    assert calls == []


def test_keyword_search_has_no_category_parameter():
    # T-409: fetch_markets never sent category to Polymarket, so keyword search
    # only looked filterable. Only get_trending_markets filters (via tag_slug).
    for fn in (polymarket_vendor.fetch_markets, polymarket_vendor.search_markets_by_keywords):
        assert "category" not in inspect.signature(fn).parameters
    assert "category" in inspect.signature(polymarket_vendor.get_trending_markets).parameters
