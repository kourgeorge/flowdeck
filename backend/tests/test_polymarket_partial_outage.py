"""T-235: a keyword search cut short by an outage must not read as "no relevant markets".

Since T-229 the search stops at the first outage answer and returns what the
earlier keywords found. Without a flag, one off-topic hit from keyword 1 made the
service say "No markets met relevance threshold" (and the relevant-markets route
an empty 200), though keywords 2..10 were never searched.
"""

import asyncio

import httpx
import requests
from fastapi import FastAPI

from auth import get_current_user_optional
from backend.data_layer.vendors import polymarket_vendor
from backend.services.polymarket_service import PARTIAL_SEARCH_NOTE, PolymarketService
from routers import polymarket as polymarket_router
from ai_engine.tradingagents.agents.utils.news_data_tools import _format_polymarket_sentiment


KEYWORDS = ["Nvidia", "AI chips", "semiconductors"]

OFF_TOPIC = {
    "id": "rain",
    "question": "Will it rain in London on Christmas Day?",
    "volume": 5000,
    "liquidity": 5000,
    "active": True,
    "closed": False,
}

RELEVANT = {
    "id": "nvda",
    "question": "Will Nvidia (NVDA) stock close above $200 this year?",
    "volume": 50000,
    "liquidity": 50000,
    "active": True,
    "closed": False,
}


class _Response:
    def __init__(self, status, body=None):
        self.status_code = status
        self.headers = {}
        self._body = body if body is not None else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self):
        return self._body


class _Session:
    """Keyword 1 answers with `first_market`; every later keyword answers 503."""

    def __init__(self, first_market):
        self.first_market = first_market
        self.requested = []

    def get(self, url, params=None, timeout=None):
        keyword = (params or {}).get("q")
        self.requested.append(keyword)
        if keyword == KEYWORDS[0]:
            return _Response(200, {"events": [{"title": "E", "markets": [dict(self.first_market)]}]})
        return _Response(503)


def _service(monkeypatch, first_market):
    session = _Session(first_market)
    monkeypatch.setattr(polymarket_vendor, "_get_session", lambda: session)
    service = PolymarketService()
    monkeypatch.setattr(
        service.keyword_generator,
        "generate_search_keywords",
        lambda ticker, company_info=None, limit=15: list(KEYWORDS),
    )

    # The real scorer's verdict on a synthetic market hinges on liquidity and
    # naming quirks; these tests are about the outage, so relevance is fixed here.
    def rank(markets, ticker, narratives, company_info=None, min_score=0.1):
        return [dict(m, relevance_score=0.9) for m in markets if m["id"] == RELEVANT["id"]]

    monkeypatch.setattr(service.scorer, "rank_markets_by_relevance", rank)
    return service, session


def _get(monkeypatch, service, path):
    async def no_company_info(ticker):
        return None

    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: service)
    monkeypatch.setattr(polymarket_router, "_fetch_company_info", no_company_info)
    app = FastAPI()
    app.include_router(polymarket_router.router)
    app.dependency_overrides[get_current_user_optional] = lambda: None

    async def call():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(call())


def test_vendor_reports_the_outage_that_cut_the_search_short(monkeypatch):
    _service(monkeypatch, RELEVANT)
    markets, outage = polymarket_vendor.search_markets_by_keywords(KEYWORDS)
    assert [m["id"] for m in markets] == ["nvda"]
    assert isinstance(outage, polymarket_vendor.PolymarketUnavailableError)


def test_vendor_reports_no_outage_when_every_keyword_was_searched(monkeypatch):
    session = _Session(RELEVANT)
    # Later keywords answer an empty search instead of 503.
    session.get = lambda url, params=None, timeout=None: (
        _Response(200, {"events": [{"title": "E", "markets": [dict(RELEVANT)]}]})
        if (params or {}).get("q") == KEYWORDS[0]
        else _Response(200, {"events": []})
    )
    monkeypatch.setattr(polymarket_vendor, "_get_session", lambda: session)
    markets, outage = polymarket_vendor.search_markets_by_keywords(KEYWORDS)
    assert [m["id"] for m in markets] == ["nvda"]
    assert outage is None


def test_off_topic_hit_then_outage_reads_as_unavailable(monkeypatch):
    service, session = _service(monkeypatch, OFF_TOPIC)
    result = service.get_ticker_sentiment("NVDA")
    assert result["error"] == "Polymarket data temporarily unavailable"
    assert result["top_markets"] == []
    # T-229 still holds: the search stopped at the first 503.
    assert session.requested == ["Nvidia", "AI chips"]

    text = _format_polymarket_sentiment("NVDA", result)
    assert "unavailable" in text
    assert "neutral" not in text.lower()


def test_off_topic_hit_then_outage_makes_relevant_route_answer_503(monkeypatch):
    service, _ = _service(monkeypatch, OFF_TOPIC)
    response = _get(monkeypatch, service, "/api/polymarket/markets/relevant/NVDA")
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "30"
    assert response.json()["detail"] == "Polymarket data temporarily unavailable"


def test_relevant_hit_then_outage_comes_back_flagged_partial(monkeypatch):
    service, _ = _service(monkeypatch, RELEVANT)
    result = service.get_ticker_sentiment("NVDA")
    assert "error" not in result
    assert [m["id"] for m in result["top_markets"]] == ["nvda"]
    assert result["partial"] is True
    assert result["note"] == PARTIAL_SEARCH_NOTE

    text = _format_polymarket_sentiment("NVDA", result)
    assert "incomplete" in text
    assert "neutral" not in text.lower()


def test_ticker_route_keeps_the_partial_flag(monkeypatch):
    service, _ = _service(monkeypatch, RELEVANT)
    response = _get(monkeypatch, service, "/api/polymarket/ticker/NVDA")
    assert response.status_code == 200
    body = response.json()
    assert body["partial"] is True
    assert body["note"] == PARTIAL_SEARCH_NOTE
    assert body["note"]
    assert [m["id"] for m in body["top_markets"]] == ["nvda"]


def test_relevant_route_keeps_list_shape_on_partial_result(monkeypatch):
    service, _ = _service(monkeypatch, RELEVANT)
    response = _get(monkeypatch, service, "/api/polymarket/markets/relevant/NVDA")
    assert response.status_code == 200
    assert [m["id"] for m in response.json()] == ["nvda"]


def test_skill_doc_describes_the_partial_ticker_answer():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
    assert '"partial": true' in text
