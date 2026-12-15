"""
GET /api/polymarket/ticker/{ticker} is public, and each request can cost a paid
LLM call plus several Polymarket searches (T-419). A bad ticker must be refused
with 422 before any lookup, a ticker with no company info must not reach the
LLM, and a server error must not echo the raw exception to the caller.
T-466 extends the same rules to the other anonymous Polymarket routes.
"""

import httpx
from fastapi import FastAPI

from auth import get_current_user_optional
from routers import polymarket as polymarket_router
from backend.services import polymarket_keyword_generator as gen
from backend.services.polymarket_service import PolymarketService

COMPANY = {"name": "NVIDIA", "sector": "Technology"}
SECRET_TEXT = "upstream said: api_key=sk-should-not-leak"


class _MemStore:
    def __init__(self):
        self.data = {}
        self.sets = []

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ttl_seconds):
        self.sets.append((key, value, ttl_seconds))
        self.data[key] = value


class _FakeVendor:
    def __init__(self):
        self.searches = []

    def search_markets_by_keywords(self, keywords, **kwargs):
        self.searches.append(list(keywords))
        return [], None


class _Calls:
    def __init__(self):
        self.llm = 0
        self.company_info = 0


def _setup(monkeypatch, company_info=None):
    calls = _Calls()
    store = _MemStore()
    vendor = _FakeVendor()

    def fake_llm(ticker_upper, info, limit):
        calls.llm += 1
        return ["GPU", "AI chips"]

    async def fake_company_info(ticker):
        calls.company_info += 1
        return dict(company_info) if company_info else None

    monkeypatch.setattr(gen, "_get_store", lambda: store)
    monkeypatch.setattr(gen, "_cache_enabled", lambda: True)
    monkeypatch.setattr(gen, "_generate_via_llm", fake_llm)

    service = PolymarketService()
    service.vendor = vendor
    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: service)
    monkeypatch.setattr(polymarket_router, "_fetch_company_info", fake_company_info)

    app = FastAPI()
    app.include_router(polymarket_router.router)
    app.dependency_overrides[get_current_user_optional] = lambda: None
    return app, calls, store, vendor


def _get(app, path):
    import asyncio

    async def run():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(run())


def test_long_ticker_is_422_with_no_lookup(monkeypatch):
    app, calls, store, vendor = _setup(monkeypatch, COMPANY)

    resp = _get(app, "/api/polymarket/ticker/" + "A" * 3000)

    assert resp.status_code == 422
    assert calls.llm == 0 and calls.company_info == 0
    assert vendor.searches == [] and store.sets == []


def test_ticker_with_space_is_422_with_no_lookup(monkeypatch):
    app, calls, store, vendor = _setup(monkeypatch, COMPANY)

    resp = _get(app, "/api/polymarket/ticker/AA%20PL")

    assert resp.status_code == 422
    assert calls.llm == 0 and calls.company_info == 0
    assert vendor.searches == []


def test_unknown_ticker_never_calls_llm(monkeypatch):
    app, calls, _, _ = _setup(monkeypatch, company_info=None)

    for _ in range(5):
        resp = _get(app, "/api/polymarket/ticker/zzqx")
        assert resp.status_code == 200
        assert resp.json()["ticker"] == "ZZQX"

    assert calls.llm == 0


def test_ticker_with_company_info_uses_llm_once_and_caches(monkeypatch):
    app, calls, store, _ = _setup(monkeypatch, COMPANY)

    for _ in range(2):
        resp = _get(app, "/api/polymarket/ticker/nvda")
        assert resp.status_code == 200
        assert "AI chips" in resp.json()["search_keywords"]

    assert calls.llm == 1
    assert [key for key, _, _ in store.sets] == ["polymarket_keywords:NVDA"]


def test_unexpected_error_is_500_without_raw_text(monkeypatch):
    app, _, _, _ = _setup(monkeypatch, COMPANY)

    class _Broken:
        def get_ticker_sentiment(self, **kwargs):
            raise RuntimeError(SECRET_TEXT)

    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: _Broken())

    resp = _get(app, "/api/polymarket/ticker/NVDA")

    assert resp.status_code == 500
    assert resp.json() == {"detail": polymarket_router.POLYMARKET_TICKER_ERROR_DETAIL}
    assert "sk-should-not-leak" not in resp.text


# T-466: the other anonymous Polymarket routes put str(e) in the answer too.
# Each one must log the real error and answer only a fixed message.
import pytest
from backend.data_layer.vendors import polymarket_vendor


class _BrokenService:
    def get_relevant_markets(self, **kwargs):
        raise RuntimeError(SECRET_TEXT)

    def get_trending_markets(self, **kwargs):
        raise RuntimeError(SECRET_TEXT)

    def health_check(self):
        raise RuntimeError(SECRET_TEXT)


def _raise(exc):
    def fn(*args, **kwargs):
        raise exc
    return fn


@pytest.mark.parametrize("path", [
    "/api/polymarket/markets/relevant/NVDA",
    "/api/polymarket/markets/trending",
])
def test_list_route_error_is_500_without_raw_text(monkeypatch, path):
    app, _, _, _ = _setup(monkeypatch, COMPANY)
    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: _BrokenService())

    resp = _get(app, path)

    assert resp.status_code == 500
    assert resp.json() == {"detail": polymarket_router.POLYMARKET_TICKER_ERROR_DETAIL}
    assert "sk-should-not-leak" not in resp.text


def test_health_error_is_unhealthy_without_raw_text(monkeypatch):
    app, _, _, _ = _setup(monkeypatch, COMPANY)
    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: _BrokenService())

    resp = _get(app, "/api/polymarket/health")

    assert resp.status_code == 200
    assert resp.json()["status"] == "unhealthy"
    assert "sk-should-not-leak" not in resp.text


@pytest.mark.parametrize("vendor_fn,path,detail", [
    ("get_market_details", "/api/polymarket/market/0xabc", "Market not found"),
    ("get_market_history", "/api/polymarket/market/0xabc/history", "Market history not found"),
])
def test_market_route_404_without_raw_text(monkeypatch, vendor_fn, path, detail):
    app, _, _, _ = _setup(monkeypatch, COMPANY)
    monkeypatch.setattr(polymarket_vendor, vendor_fn, _raise(polymarket_vendor.PolymarketAPIError(SECRET_TEXT)))

    resp = _get(app, path)

    assert resp.status_code == 404
    assert resp.json() == {"detail": detail}
    assert "sk-should-not-leak" not in resp.text


@pytest.mark.parametrize("vendor_fn,path", [
    ("get_market_details", "/api/polymarket/market/0xabc"),
    ("get_market_history", "/api/polymarket/market/0xabc/history"),
])
def test_market_route_500_without_raw_text(monkeypatch, vendor_fn, path):
    app, _, _, _ = _setup(monkeypatch, COMPANY)
    monkeypatch.setattr(polymarket_vendor, vendor_fn, _raise(RuntimeError(SECRET_TEXT)))

    resp = _get(app, path)

    assert resp.status_code == 500
    assert resp.json() == {"detail": polymarket_router.POLYMARKET_TICKER_ERROR_DETAIL}
    assert "sk-should-not-leak" not in resp.text


def test_relevant_markets_bad_ticker_is_422_with_no_lookup(monkeypatch):
    app, calls, store, vendor = _setup(monkeypatch, COMPANY)

    resp = _get(app, "/api/polymarket/markets/relevant/not-a-ticker!!")

    assert resp.status_code == 422
    assert calls.llm == 0 and calls.company_info == 0
    assert vendor.searches == [] and store.sets == []


def test_relevant_markets_upper_cases_ticker(monkeypatch):
    app, _, _, _ = _setup(monkeypatch, COMPANY)
    seen = []

    class _Service:
        def get_relevant_markets(self, ticker, **kwargs):
            seen.append(ticker)
            return []

    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: _Service())

    resp = _get(app, "/api/polymarket/markets/relevant/nvda")

    assert resp.status_code == 200
    assert seen == ["NVDA"]


# T-467: get_ticker_sentiment caught every error itself and put str(e) into a
# normal 200 answer, so the router's fixed-message handler never ran and the
# ticker page showed the raw text.
def _service_with_broken_scorer(monkeypatch):
    app, _, _, vendor = _setup(monkeypatch, COMPANY)
    service = polymarket_router.get_polymarket_service()
    vendor.search_markets_by_keywords = lambda keywords, **kw: ([{"id": "m1", "question": "GPU demand?"}], None)

    class _BrokenScorer:
        def rank_markets_by_relevance(self, *args, **kwargs):
            raise RuntimeError(SECRET_TEXT)

    service.scorer = _BrokenScorer()
    return app, service


def test_service_error_is_fixed_message_without_raw_text(monkeypatch):
    from backend.services import polymarket_service

    _, service = _service_with_broken_scorer(monkeypatch)

    result = service.get_ticker_sentiment("AAPL", company_info=COMPANY)

    assert result["error"] == polymarket_service.POLYMARKET_TICKER_ERROR_DETAIL
    assert "sk-should-not-leak" not in repr(result)


def test_ticker_route_service_error_is_fixed_message_without_raw_text(monkeypatch):
    app, _ = _service_with_broken_scorer(monkeypatch)

    resp = _get(app, "/api/polymarket/ticker/AAPL")

    assert resp.status_code == 200
    assert resp.json()["error"] == polymarket_router.POLYMARKET_TICKER_ERROR_DETAIL
    assert "sk-should-not-leak" not in resp.text
