"""/api/data/reddit-company-social: a Reddit outage is a 503, not "no chatter" (T-365).

Before, every subreddit's error was skipped, so a full outage came back as "" (cached 15 min)
and the analysts read it as "retail discussion is quiet". Missing API keys and a bad date were
bare 500s.
"""

from __future__ import annotations

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from ai_engine.agent.tool import ExecutionContext
from ai_engine.agent.tools.reddit import RedditCompanySocialTool
from ai_engine.tradingagents.agents.utils import news_data_tools as ndt
from ai_engine.tradingagents.datasources import info_service_client as isc
from data_layer import market
from data_layer.vendors import reddit_utils
from routers.data_api import router as data_router
from services import data_cache

PARAMS = {"start_date": "2026-12-01", "end_date": "2026-12-12", "search_terms": "Apple,AAPL"}
PATH = "/api/data/reddit-company-social/AAPL"
UNAVAILABLE = {"detail": "Reddit is temporarily unavailable, try again shortly"}


class _Subreddit:
    def __init__(self, fail: bool):
        self.fail = fail

    def top(self, **_k):
        if self.fail:
            raise RuntimeError("503 Service Unavailable")
        return []


class _FakeReddit:
    def __init__(self, failing):
        self.failing = failing
        self.calls = 0

    def subreddit(self, name):
        self.calls += 1
        return _Subreddit(self.failing is True or name in self.failing)


@pytest.fixture
def fresh_cache(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    original = data_cache._store
    data_cache._store = data_cache._TTLStore(maxsize=128)
    data_cache.clear_cache()
    yield
    data_cache.clear_cache()
    data_cache._store = original


@pytest.fixture
def client(monkeypatch, fresh_cache):
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


def _reddit(monkeypatch, failing):
    fake = _FakeReddit(failing)
    clients = {"n": 0}

    def get_client():
        clients["n"] += 1
        return fake

    monkeypatch.setattr(reddit_utils, "get_reddit_client", get_client)
    return clients


def test_all_subreddits_failing_is_503_and_not_cached(monkeypatch, client):
    clients = _reddit(monkeypatch, failing=True)
    for _ in range(2):
        resp = client.get(PATH, params=PARAMS)
        assert resp.status_code == 503, resp.text
        assert resp.headers["Retry-After"] == "30"
        assert resp.json() == UNAVAILABLE
    # The second call went back to Reddit: the outage was not cached as "".
    assert clients["n"] == 2


def test_some_failing_others_empty_is_200_empty(monkeypatch, client):
    _reddit(monkeypatch, failing={"wallstreetbets", "stocks"})
    resp = client.get(PATH, params=PARAMS)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ticker": "AAPL", "data": ""}


def test_missing_keys_is_503(monkeypatch, client):
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(reddit_utils, "PRAW_AVAILABLE", True)
    resp = client.get(PATH, params=PARAMS)
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "30"
    assert resp.json() == UNAVAILABLE


@pytest.mark.parametrize("field,bad", [("start_date", "12/01/2026"), ("end_date", "2026-1-5"), ("end_date", "2026-13-45")])
def test_bad_date_is_422(monkeypatch, client, field, bad):
    clients = _reddit(monkeypatch, failing=True)
    resp = client.get(PATH, params={**PARAMS, field: bad})
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "start_date and end_date must be YYYY-MM-DD"}
    assert clients["n"] == 0


def test_openapi_lists_the_503_and_422(client):
    op = client.app.openapi()["paths"]["/api/data/reddit-company-social/{ticker}"]["get"]
    examples = op["responses"]["503"]["content"]["application/json"]["examples"]
    assert examples["reddit_down"]["value"] == UNAVAILABLE
    assert "422" in op["responses"]


# --- agent tools: the backend's 503 must read as "unavailable", not "quiet" ---


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Server Error", response=self)

    def json(self):
        return self._body


def _backend_answers(monkeypatch, resp):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: resp)


def test_agent_tools_turn_503_into_unavailable_note(monkeypatch):
    _backend_answers(monkeypatch, _Resp(503, UNAVAILABLE))
    note = ndt.get_reddit_company_social.invoke(
        {"ticker": "AAPL", "start_date": "2026-12-01", "end_date": "2026-12-12", "search_terms": ["Apple"]}
    )
    assert note == ndt.reddit_unavailable_note("AAPL")
    assert "Reddit was unavailable" in note and "not a quiet one" in note

    result = RedditCompanySocialTool().execute(ExecutionContext(), ticker="AAPL", search_terms=["Apple"])
    assert result.ok is True
    assert result.data == note


def test_agent_tool_keeps_real_empty_feed(monkeypatch):
    _backend_answers(monkeypatch, _Resp(200, {"ticker": "AAPL", "data": ""}))
    result = RedditCompanySocialTool().execute(ExecutionContext(), ticker="AAPL", search_terms=["Apple"])
    assert result.ok is True
    assert result.data == ""


def test_agent_tool_other_errors_stay_errors(monkeypatch):
    _backend_answers(monkeypatch, _Resp(500, {"detail": "boom"}))
    result = RedditCompanySocialTool().execute(ExecutionContext(), ticker="AAPL", search_terms=["Apple"])
    assert result.ok is False
