"""A Polymarket outage must read as "temporarily unavailable", not "no relevant markets" (T-225).

Every keyword search used to swallow its error and the service turned any exception
into [], so the outage branch never ran and the UI, the list routes and the social
analyst all reported an empty result as if Polymarket simply had nothing to show.
"""

import httpx
import pytest
import requests
from fastapi import FastAPI

from auth import get_current_user_optional
from backend.data_layer.vendors import polymarket_vendor
from backend.services.polymarket_service import PolymarketService
from routers import polymarket as polymarket_router
from ai_engine.tradingagents.agents.utils.news_data_tools import _format_polymarket_sentiment


class _Response:
    def __init__(self, payload):
        self.status_code = 200
        self.headers = {}
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _Session:
    """Stands in for the vendor's requests session; `handler(params)` decides each answer."""

    def __init__(self, handler):
        self.handler = handler

    def get(self, url, params=None, timeout=None):
        return self.handler(params or {})


def _connection_refused(params):
    raise requests.exceptions.ConnectionError("connection refused")


def _patch_http(monkeypatch, handler):
    monkeypatch.setattr(polymarket_vendor, "_get_session", lambda: _Session(handler))


def _service(monkeypatch):
    service = PolymarketService()
    monkeypatch.setattr(
        service.keyword_generator,
        "generate_search_keywords",
        lambda ticker, company_info=None, limit=15: ["Apple", "iPhone"],
    )
    return service


def test_ticker_sentiment_reports_outage_when_every_keyword_fails(monkeypatch):
    _patch_http(monkeypatch, _connection_refused)
    result = _service(monkeypatch).get_ticker_sentiment("AAPL")
    assert result["error"] == "Polymarket data temporarily unavailable"
    assert result["top_markets"] == []


def _app(monkeypatch, service):
    async def no_company_info(ticker):
        return None

    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: service)
    monkeypatch.setattr(polymarket_router, "_fetch_company_info", no_company_info)
    app = FastAPI()
    app.include_router(polymarket_router.router)
    app.dependency_overrides[get_current_user_optional] = lambda: None
    return app


@pytest.mark.parametrize("path", ["/api/polymarket/markets/relevant/AAPL", "/api/polymarket/markets/trending"])
def test_list_routes_answer_503_with_retry_after_on_outage(monkeypatch, path):
    import asyncio

    _patch_http(monkeypatch, _connection_refused)
    app = _app(monkeypatch, _service(monkeypatch))

    async def call():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    response = asyncio.run(call())
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "30"
    assert response.json()["detail"] == "Polymarket data temporarily unavailable"


def test_one_failed_keyword_does_not_hide_another_keywords_market(monkeypatch):
    market = {"id": "m1", "question": "Will Apple ship a foldable iPhone?", "volume": 5000, "liquidity": 5000}

    def handler(params):
        if params.get("q") == "Apple":
            raise requests.exceptions.ConnectionError("flaky")
        return _Response({"events": [{"title": "iPhone", "markets": [dict(market)]}]})

    _patch_http(monkeypatch, handler)
    markets = polymarket_vendor.search_markets_by_keywords(["Apple", "iPhone"])
    assert [m["id"] for m in markets] == ["m1"]
    assert markets[0]["matched_keyword"] == "iPhone"


def test_analyst_text_says_unavailable_not_neutral():
    text = _format_polymarket_sentiment(
        "AAPL",
        {"error": "Polymarket data temporarily unavailable", "top_markets": [], "market_count": 0},
    )
    assert "unavailable" in text
    assert "neutral" not in text.lower()


def test_skill_md_describes_the_polymarket_outage_answers():
    # Agents read SKILL.md, not the code; without this they treat the outage as "no markets" (T-226).
    from pathlib import Path

    skill = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
    assert polymarket_router.POLYMARKET_UNAVAILABLE_DETAIL in skill


@pytest.mark.parametrize("path", ["/api/polymarket/markets/relevant/{ticker}", "/api/polymarket/markets/trending"])
def test_openapi_lists_the_polymarket_503(path):
    app = FastAPI()
    app.include_router(polymarket_router.router)
    response_503 = app.openapi()["paths"][path]["get"]["responses"]["503"]
    example = response_503["content"]["application/json"]["example"]
    assert example["detail"] == polymarket_router.POLYMARKET_UNAVAILABLE_DETAIL


class _StatusResponse(_Response):
    def __init__(self, status_code, headers=None):
        super().__init__({})
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code} error", response=self)


# (status, headers Polymarket sends, Retry-After we expect on our 503)
OUTAGE_ANSWERS = [
    (502, {}, "30"),
    (503, {}, "30"),
    (429, {"Retry-After": "120"}, "120"),
]


def _answer(status, headers=None):
    return lambda params: _StatusResponse(status, headers)


@pytest.mark.parametrize("status,headers,_expected", OUTAGE_ANSWERS)
def test_ticker_sentiment_reports_outage_on_5xx_and_429(monkeypatch, status, headers, _expected):
    # A 502/503/429 is Polymarket's usual outage, not "no relevant markets" (T-227).
    _patch_http(monkeypatch, _answer(status, headers))
    result = _service(monkeypatch).get_ticker_sentiment("AAPL")
    assert result["error"] == "Polymarket data temporarily unavailable"


def _get(app, path):
    import asyncio

    async def call():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(call())


@pytest.mark.parametrize("status,headers,expected_retry_after", OUTAGE_ANSWERS)
@pytest.mark.parametrize("path", ["/api/polymarket/markets/relevant/AAPL", "/api/polymarket/markets/trending"])
def test_list_routes_answer_503_on_5xx_and_429(monkeypatch, path, status, headers, expected_retry_after):
    _patch_http(monkeypatch, _answer(status, headers))
    response = _get(_app(monkeypatch, _service(monkeypatch)), path)
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == expected_retry_after
    assert response.json()["detail"] == "Polymarket data temporarily unavailable"


@pytest.mark.parametrize("sent,expected", [("0", "1"), ("86400", "300"), ("soon", "30")])
def test_rate_limit_retry_after_is_bounded(monkeypatch, sent, expected):
    _patch_http(monkeypatch, _answer(429, {"Retry-After": sent}))
    response = _get(_app(monkeypatch, _service(monkeypatch)), "/api/polymarket/markets/trending")
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == expected


def test_rate_limit_error_is_not_rewrapped_by_the_catch_all(monkeypatch):
    _patch_http(monkeypatch, _answer(429, {"Retry-After": "45"}))
    with pytest.raises(polymarket_vendor.PolymarketRateLimitError) as info:
        polymarket_vendor._make_request("https://example.invalid")
    assert info.value.retry_after == 45
    assert isinstance(info.value, polymarket_vendor.PolymarketUnavailableError)


def test_400_is_not_an_outage(monkeypatch):
    # A bad query is our problem, not Polymarket being down: no "temporarily
    # unavailable" and no 503.
    _patch_http(monkeypatch, _answer(400))
    service = _service(monkeypatch)
    result = service.get_ticker_sentiment("AAPL")
    assert result["error"] != "Polymarket data temporarily unavailable"
    for path in ["/api/polymarket/markets/relevant/AAPL", "/api/polymarket/markets/trending"]:
        response = _get(_app(monkeypatch, service), path)
        assert response.status_code == 200
        assert response.json() == []


def test_one_keyword_answering_503_does_not_hide_another_keywords_market(monkeypatch):
    market = {"id": "m1", "question": "Will Apple ship a foldable iPhone?", "volume": 5000, "liquidity": 5000}

    def handler(params):
        if params.get("q") == "Apple":
            return _StatusResponse(503)
        return _Response({"events": [{"title": "iPhone", "markets": [dict(market)]}]})

    _patch_http(monkeypatch, handler)
    markets = polymarket_vendor.search_markets_by_keywords(["Apple", "iPhone"])
    assert [m["id"] for m in markets] == ["m1"]
