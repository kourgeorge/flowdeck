"""T-229: the keyword search stops at the first Polymarket outage answer.

Each keyword used to be tried in turn even while Polymarket answered 503, so a
10-keyword search during an outage took ~40 requests and ~60 s before saying
"unavailable". These tests swap in a fake session that records which keywords
were requested.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from data_layer.vendors import polymarket_vendor as pv


KEYWORDS = [f"kw{i}" for i in range(1, 11)]


def _market(market_id):
    return {
        "id": market_id,
        "question": f"Question {market_id}?",
        "volume": 1000,
        "liquidity": 1000,
        "active": True,
        "closed": False,
    }


class _FakeResponse:
    def __init__(self, status, body=None):
        self.status_code = status
        self.headers = {}
        self._body = body if body is not None else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._body


class _FakeSession:
    """Answers per keyword from a dict: an int is a status, a list is markets."""

    def __init__(self, answers, default=503):
        self.answers = answers
        self.default = default
        self.requested = []

    def get(self, url, params=None, timeout=None):
        keyword = (params or {}).get("q")
        self.requested.append(keyword)
        answer = self.answers.get(keyword, self.default)
        if isinstance(answer, int):
            return _FakeResponse(answer)
        return _FakeResponse(200, {"events": [{"title": "E", "markets": answer}]})


def _use(monkeypatch, session):
    monkeypatch.setattr(pv, "_get_session", lambda: session)
    return session


def test_all_503_stops_after_first_keyword(monkeypatch):
    session = _use(monkeypatch, _FakeSession({}, default=503))

    with pytest.raises(pv.PolymarketUnavailableError):
        pv.search_markets_by_keywords(KEYWORDS)

    assert session.requested == ["kw1"]


def test_all_429_stops_after_first_keyword(monkeypatch):
    session = _use(monkeypatch, _FakeSession({}, default=429))

    with pytest.raises(pv.PolymarketRateLimitError):
        pv.search_markets_by_keywords(KEYWORDS)

    assert session.requested == ["kw1"]


def test_outage_after_a_hit_returns_partial_result(monkeypatch):
    session = _use(
        monkeypatch,
        _FakeSession({"kw1": [_market("m1")], "kw2": 503, "kw3": [_market("m3")]}),
    )

    result, outage = pv.search_markets_by_keywords(KEYWORDS)

    assert [m["id"] for m in result] == ["m1"]
    assert result[0]["matched_keyword"] == "kw1"
    assert isinstance(outage, pv.PolymarketUnavailableError)
    assert session.requested == ["kw1", "kw2"]


def test_plain_400_on_one_keyword_still_tries_the_next(monkeypatch):
    session = _use(
        monkeypatch,
        _FakeSession({"kw1": 400, "kw2": [_market("m2")]}, default=200),
    )
    # Keywords past kw2 answer an empty search, not an outage.
    session.answers.update({k: [] for k in KEYWORDS[2:]})

    result, outage = pv.search_markets_by_keywords(KEYWORDS)

    assert [m["id"] for m in result] == ["m2"]
    # A plain 400 is not an outage, so the search is not reported as cut short.
    assert outage is None
    assert session.requested[:2] == ["kw1", "kw2"]


def test_400_then_outage_raises_the_outage(monkeypatch):
    session = _use(monkeypatch, _FakeSession({"kw1": 400}, default=503))

    with pytest.raises(pv.PolymarketUnavailableError):
        pv.search_markets_by_keywords(KEYWORDS)

    assert session.requested == ["kw1", "kw2"]


@pytest.fixture
def server_503(monkeypatch):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(parse_qs(urlparse(self.path).query).get("q", [None])[0])
            body = json.dumps({"error": "down"}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(pv, "POLYMARKET_API_BASE_URL", f"http://127.0.0.1:{server.server_port}")

    real_get_session = pv._get_session

    def fast_session():
        # Same retry settings as the real session, minus the backoff wait.
        session = real_get_session()
        retry = session.get_adapter("http://").max_retries
        fast = Retry(
            total=retry.total,
            read=retry.read,
            backoff_factor=0,
            status_forcelist=retry.status_forcelist,
            allowed_methods=retry.allowed_methods,
            raise_on_status=retry.raise_on_status,
            respect_retry_after_header=retry.respect_retry_after_header,
        )
        session.mount("http://", HTTPAdapter(max_retries=fast))
        return session

    monkeypatch.setattr(pv, "_get_session", fast_session)
    try:
        yield hits
    finally:
        server.shutdown()
        server.server_close()


def test_real_session_503_only_hits_first_keyword(server_503):
    with pytest.raises(pv.PolymarketUnavailableError):
        pv.search_markets_by_keywords(KEYWORDS)

    # The session still retries (1 try + 3 retries), but only for kw1.
    assert set(server_503) == {"kw1"}
    assert len(server_503) == 4


@pytest.fixture
def hanging_server(monkeypatch):
    """Accepts each connection and reads the request, but never answers."""
    hits = []
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            release.wait(10)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    monkeypatch.setattr(pv, "POLYMARKET_API_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(pv, "REQUEST_TIMEOUT", 1)
    try:
        yield hits
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_session_does_not_retry_read_timeouts():
    # A hanging Polymarket used to cost 4 attempts x the full timeout.
    retry = pv._get_session().get_adapter("https://").max_retries
    assert retry.read is False
    assert retry.total == 3
    assert 503 in retry.status_forcelist and 429 in retry.status_forcelist
    assert pv.REQUEST_TIMEOUT <= 10


def test_hanging_server_one_keyword_makes_one_attempt(hanging_server):
    import time

    start = time.monotonic()
    with pytest.raises(pv.PolymarketUnavailableError):
        pv.search_markets_by_keywords(KEYWORDS)
    elapsed = time.monotonic() - start

    assert len(hanging_server) == 1
    assert elapsed < 4


# --- T-315: an error on every keyword, a 403 or a non-JSON 200 is an outage ---
#
# These use the backend.* import path because the router catches that module's
# PolymarketUnavailableError; the data_layer.* alias above may be a separate copy.

import asyncio

import httpx
from fastapi import FastAPI

from auth import get_current_user_optional
from backend.data_layer.vendors import polymarket_vendor as bpv
from backend.services.polymarket_service import PolymarketService
from routers import polymarket as polymarket_router


class _NotJsonResponse(_FakeResponse):
    def __init__(self):
        super().__init__(200)

    def json(self):
        raise requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)


class _AnswerSession:
    def __init__(self, answer):
        self.answer = answer

    def get(self, url, params=None, timeout=None):
        return self.answer(url, params or {})


def _service_with_keywords(monkeypatch, keywords=("Apple", "iPhone")):
    service = PolymarketService()
    monkeypatch.setattr(
        service.keyword_generator,
        "generate_search_keywords",
        lambda ticker, company_info=None, limit=15: list(keywords),
    )
    return service


def _app(monkeypatch, service):
    async def no_company_info(ticker):
        return None

    monkeypatch.setattr(polymarket_router, "get_polymarket_service", lambda: service)
    monkeypatch.setattr(polymarket_router, "_fetch_company_info", no_company_info)
    app = FastAPI()
    app.include_router(polymarket_router.router)
    app.dependency_overrides[get_current_user_optional] = lambda: None
    return app


def _get(app, path):
    async def call():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(call())


def _every_keyword_raises_403(monkeypatch):
    # The plain API error the scout reproduced, raised straight from fetch_markets.
    def fail(**kwargs):
        raise bpv.PolymarketAPIError("HTTP error: 403 Client Error: Forbidden")

    monkeypatch.setattr(bpv, "fetch_markets", fail)


def test_every_keyword_plain_error_reports_outage(monkeypatch):
    _every_keyword_raises_403(monkeypatch)
    result = _service_with_keywords(monkeypatch).get_ticker_sentiment("AAPL")
    assert result["error"] == "Polymarket data temporarily unavailable"


def test_every_keyword_plain_error_relevant_route_answers_503(monkeypatch):
    _every_keyword_raises_403(monkeypatch)
    response = _get(_app(monkeypatch, _service_with_keywords(monkeypatch)), "/api/polymarket/markets/relevant/AAPL")
    assert response.status_code == 503
    assert response.json()["detail"] == "Polymarket data temporarily unavailable"


def test_403_from_polymarket_is_unavailable(monkeypatch):
    monkeypatch.setattr(bpv, "_get_session", lambda: _AnswerSession(lambda u, p: _FakeResponse(403)))
    with pytest.raises(bpv.PolymarketUnavailableError):
        bpv.get_trending_markets()


def test_non_json_200_trending_route_answers_503(monkeypatch):
    monkeypatch.setattr(bpv, "_get_session", lambda: _AnswerSession(lambda u, p: _NotJsonResponse()))
    response = _get(_app(monkeypatch, PolymarketService()), "/api/polymarket/markets/trending")
    assert response.status_code == 503
    assert response.json()["detail"] == "Polymarket data temporarily unavailable"


def test_one_keyword_400_other_keyword_market_is_kept(monkeypatch):
    def answer(url, params):
        if params.get("q") == "Apple":
            return _FakeResponse(400)
        return _FakeResponse(200, {"events": [{"title": "E", "markets": [_market("m2")]}]})

    monkeypatch.setattr(bpv, "_get_session", lambda: _AnswerSession(answer))
    result, outage = bpv.search_markets_by_keywords(["Apple", "iPhone"])
    assert [m["id"] for m in result] == ["m2"]
    assert outage is None


def test_400_is_still_a_plain_api_error(monkeypatch):
    monkeypatch.setattr(bpv, "_get_session", lambda: _AnswerSession(lambda u, p: _FakeResponse(400)))
    with pytest.raises(bpv.PolymarketAPIError) as info:
        bpv.get_market_details("bad")
    assert not isinstance(info.value, bpv.PolymarketUnavailableError)


def test_single_market_404_stays_not_found(monkeypatch):
    monkeypatch.setattr(bpv, "_get_session", lambda: _AnswerSession(lambda u, p: _FakeResponse(404)))
    response = _get(_app(monkeypatch, PolymarketService()), "/api/polymarket/market/0xmissing")
    assert response.status_code == 404
