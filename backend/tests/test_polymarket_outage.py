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


def test_connection_error_on_first_keyword_stops_the_search(monkeypatch):
    # T-229: an outage on keyword 1 stops the search at once instead of
    # trying every keyword with retries, and with nothing found yet it raises.
    market = {"id": "m1", "question": "Will Apple ship a foldable iPhone?", "volume": 5000, "liquidity": 5000}
    asked = []

    def handler(params):
        asked.append(params.get("q"))
        if params.get("q") == "Apple":
            raise requests.exceptions.ConnectionError("flaky")
        return _Response({"events": [{"title": "iPhone", "markets": [dict(market)]}]})

    _patch_http(monkeypatch, handler)
    with pytest.raises(polymarket_vendor.PolymarketUnavailableError):
        polymarket_vendor.search_markets_by_keywords(["Apple", "iPhone"])
    assert asked == ["Apple"]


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


def test_503_on_first_keyword_stops_the_search(monkeypatch):
    # T-229: a 503 on keyword 1 is an outage, so the search stops and raises
    # rather than spending retries on keywords that would hit the same outage.
    market = {"id": "m1", "question": "Will Apple ship a foldable iPhone?", "volume": 5000, "liquidity": 5000}
    asked = []

    def handler(params):
        asked.append(params.get("q"))
        if params.get("q") == "Apple":
            return _StatusResponse(503)
        return _Response({"events": [{"title": "iPhone", "markets": [dict(market)]}]})

    _patch_http(monkeypatch, handler)
    with pytest.raises(polymarket_vendor.PolymarketUnavailableError):
        polymarket_vendor.search_markets_by_keywords(["Apple", "iPhone"])
    assert asked == ["Apple"]


# --- A real local HTTP server, so the real session, adapter and urllib3 Retry run.
# The fakes above return responses straight from session.get and never touch
# urllib3, which is where a real 429/5xx is retried and then either handed back
# or turned into RetryError.

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@pytest.fixture
def polymarket_server(monkeypatch):
    """Starts a server answering `state["status"]` (plus `state["headers"]`) to every GET."""
    state = {"status": 503, "headers": {}, "hits": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["hits"] += 1
            self.send_response(state["status"])
            for name, value in state["headers"].items():
                self.send_header(name, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    monkeypatch.setattr(polymarket_vendor, "POLYMARKET_API_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    # Keep the real Retry, only without the 1-2-4 s backoff, so the test stays fast.
    real_retry = polymarket_vendor.Retry
    monkeypatch.setattr(polymarket_vendor, "Retry", lambda **kw: real_retry(**{**kw, "backoff_factor": 0}))
    yield state
    server.shutdown()
    server.server_close()


REAL_OUTAGE_ANSWERS = [
    (503, {}, "30"),
    (429, {"Retry-After": "120"}, "120"),
]


@pytest.mark.parametrize("status,headers,_expected", REAL_OUTAGE_ANSWERS)
def test_real_server_outage_reads_as_unavailable_for_ticker(monkeypatch, polymarket_server, status, headers, _expected):
    polymarket_server.update(status=status, headers=headers)
    result = _service(monkeypatch).get_ticker_sentiment("AAPL")
    assert result["error"] == "Polymarket data temporarily unavailable"
    # The session really retried (1 try + 3 retries per keyword), so urllib3 ran.
    assert polymarket_server["hits"] >= 4


@pytest.mark.parametrize("status,headers,expected_retry_after", REAL_OUTAGE_ANSWERS)
@pytest.mark.parametrize("path", ["/api/polymarket/markets/relevant/AAPL", "/api/polymarket/markets/trending"])
def test_real_server_outage_gives_503_on_list_routes(
    monkeypatch, polymarket_server, path, status, headers, expected_retry_after
):
    polymarket_server.update(status=status, headers=headers)
    response = _get(_app(monkeypatch, _service(monkeypatch)), path)
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == expected_retry_after
    assert response.json()["detail"] == "Polymarket data temporarily unavailable"


def test_real_server_400_is_not_an_outage(monkeypatch, polymarket_server):
    polymarket_server.update(status=400)
    with pytest.raises(polymarket_vendor.PolymarketAPIError) as info:
        polymarket_vendor._make_request(f"{polymarket_vendor.POLYMARKET_API_BASE_URL}/markets")
    assert not isinstance(info.value, polymarket_vendor.PolymarketUnavailableError)


@pytest.mark.parametrize("status", [503, 429])
def test_retry_error_from_the_session_is_an_outage(monkeypatch, polymarket_server, status):
    # A Retry that raises when it gives up (urllib3's default) surfaces as
    # requests' RetryError; that must still read as an outage, not an API error.
    polymarket_server.update(status=status)
    real_retry = polymarket_vendor.Retry
    monkeypatch.setattr(polymarket_vendor, "Retry", lambda **kw: real_retry(**{**kw, "raise_on_status": True}))
    with pytest.raises(polymarket_vendor.PolymarketUnavailableError):
        polymarket_vendor._make_request(f"{polymarket_vendor.POLYMARKET_API_BASE_URL}/markets")


def test_session_does_not_sleep_out_polymarkets_retry_after(monkeypatch, polymarket_server):
    # Honouring a 429's Retry-After inside the session would block one keyword
    # search for minutes; we pass it on to our caller instead.
    import time

    polymarket_server.update(status=429, headers={"Retry-After": "5"})
    started = time.monotonic()
    with pytest.raises(polymarket_vendor.PolymarketRateLimitError) as info:
        polymarket_vendor._make_request(f"{polymarket_vendor.POLYMARKET_API_BASE_URL}/markets")
    assert time.monotonic() - started < 3
    assert info.value.retry_after == 5


# The market details and history routes used to turn every Polymarket error,
# outages included, into 404 "Market not found", so clients took the ID for
# wrong and never retried (T-228).
MARKET_ROUTES = ["/api/polymarket/market/0xabc", "/api/polymarket/market/0xabc/history"]


@pytest.mark.parametrize("status,headers,expected_retry_after", OUTAGE_ANSWERS)
@pytest.mark.parametrize("path", MARKET_ROUTES)
def test_market_routes_answer_503_on_5xx_and_429(monkeypatch, path, status, headers, expected_retry_after):
    _patch_http(monkeypatch, _answer(status, headers))
    response = _get(_app(monkeypatch, _service(monkeypatch)), path)
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == expected_retry_after
    assert response.json()["detail"] == "Polymarket data temporarily unavailable"


@pytest.mark.parametrize("path", MARKET_ROUTES)
def test_market_routes_answer_503_on_connection_refused(monkeypatch, path):
    _patch_http(monkeypatch, _connection_refused)
    response = _get(_app(monkeypatch, _service(monkeypatch)), path)
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "30"


@pytest.mark.parametrize("path", MARKET_ROUTES)
def test_market_routes_still_answer_404_for_an_unknown_market(monkeypatch, path):
    _patch_http(monkeypatch, _answer(404))
    response = _get(_app(monkeypatch, _service(monkeypatch)), path)
    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()
    assert "Retry-After" not in response.headers


@pytest.mark.parametrize("status,headers,expected_retry_after", REAL_OUTAGE_ANSWERS)
@pytest.mark.parametrize("path", MARKET_ROUTES)
def test_real_server_outage_gives_503_on_market_routes(
    monkeypatch, polymarket_server, path, status, headers, expected_retry_after
):
    polymarket_server.update(status=status, headers=headers)
    response = _get(_app(monkeypatch, _service(monkeypatch)), path)
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == expected_retry_after


@pytest.mark.parametrize("path", MARKET_ROUTES)
def test_real_server_404_still_reads_as_market_not_found(monkeypatch, polymarket_server, path):
    polymarket_server.update(status=404)
    response = _get(_app(monkeypatch, _service(monkeypatch)), path)
    assert response.status_code == 404


@pytest.mark.parametrize("path", ["/api/polymarket/market/{market_id}", "/api/polymarket/market/{market_id}/history"])
def test_openapi_lists_the_polymarket_503_on_market_routes(path):
    app = FastAPI()
    app.include_router(polymarket_router.router)
    response_503 = app.openapi()["paths"][path]["get"]["responses"]["503"]
    example = response_503["content"]["application/json"]["example"]
    assert example["detail"] == polymarket_router.POLYMARKET_UNAVAILABLE_DETAIL


def test_docs_list_the_market_routes_under_the_outage_answer():
    from pathlib import Path

    import api_docs

    backend = Path(__file__).resolve().parents[1]
    skill = (backend / "SKILL.md").read_text()
    outage = skill[skill.index("If Polymarket itself is down"):]
    outage = outage[: outage.index("---")]
    assert "/market/{market_id}`" in outage and "/market/{market_id}/history" in outage
    row_503 = next(line for line in Path(api_docs.__file__).read_text().splitlines() if line.startswith("| 503 |"))
    assert "/market/{market_id}/history" in row_503


def test_skill_md_polymarket_outage_text_matches_code():
    """SKILL.md must not call Retry-After a fixed 30, and the tips must name the market routes (T-230)."""
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
    start = text.index("If Polymarket itself is down")
    section = text[start : start + 1200]
    assert "Retry-After: 30" not in section
    assert "Polymarket's own value" in section
    tips = text[text.index("Treat 503 as") :][:900]
    assert "/market/{market_id}/history" in tips
