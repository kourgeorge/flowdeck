"""A Yahoo outage on market movers must answer 503, not empty lists (T-282).

After T-280 the data layer still turned the outage into {"gainers": [], ...} as a 200,
so the chat agent and the daily briefing read "Yahoo is down" as "no movers today".
Yahoo, the info-service HTTP call and the cache are all faked here; no network.
"""

from __future__ import annotations

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from ai_engine.agent.tool import ExecutionContext
from ai_engine.agent.tools.market_movers import OUTAGE_MESSAGE, MarketMoversTool
from ai_engine.briefing_agent import context_builder
from ai_engine.tradingagents.datasources import info_service_client as isc
from data_layer import market
from data_layer.vendors import yahoo_query
from routers.data_api import router as data_router
from services import data_cache

COUNTS = (8, 6)  # 8 is pre-filled by the refresher; 6 (portfolio dashboard) never is


def _movers(symbol="NVDA"):
    row = {"symbol": symbol, "regularMarketPrice": 10.0}
    return {"gainers": [row], "losers": [row], "most_active": [row]}


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    monkeypatch.setattr(data_cache, "_store", data_cache._TTLStore(maxsize=128))
    state = {"answer": _movers(), "calls": 0}

    def fake_movers(count=8):
        state["calls"] += 1
        answer = state["answer"]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(market.yahoo_query, "get_daily_market_movers", fake_movers)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    state["client"] = TestClient(app)
    state["layer"] = layer
    return state


def _outage():
    return yahoo_query._provider_unavailable("market movers", "screener", TimeoutError("down"))


@pytest.mark.parametrize("count", COUNTS)
def test_outage_answers_503_and_is_not_cached(setup, count):
    setup["answer"] = _outage()
    for _ in range(2):
        resp = setup["client"].get("/api/data/market-movers", params={"count": count})
        assert resp.status_code == 503, resp.text
        assert resp.headers["Retry-After"] == "30"
    assert setup["calls"] == 2  # both went back to Yahoo
    assert data_cache._store.get(f"market_movers:{count}") is None


@pytest.mark.parametrize("count", COUNTS)
def test_real_movers_answer_200_and_are_cached(setup, count):
    resp = setup["client"].get("/api/data/market-movers", params={"count": count})
    assert resp.status_code == 200
    assert resp.json()["gainers"][0]["symbol"] == "NVDA"
    assert data_cache._store.get(f"market_movers:{count}") is not None


@pytest.mark.parametrize("count", COUNTS)
def test_all_empty_answer_is_200_but_not_cached(setup, count):
    # A working Yahoo can really have no movers (weekend): that is a 200, just not cached.
    setup["answer"] = {"gainers": [], "losers": [], "most_active": []}
    resp = setup["client"].get("/api/data/market-movers", params={"count": count})
    assert resp.status_code == 200
    assert resp.json() == {"gainers": [], "losers": [], "most_active": []}
    assert data_cache._store.get(f"market_movers:{count}") is None


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self._body


def test_chat_tool_reports_outage_on_503(monkeypatch):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: _Resp(503, {"detail": "down"}))
    result = MarketMoversTool().execute(ExecutionContext(), count=8)
    assert result.ok is False
    assert result.error["message"] == OUTAGE_MESSAGE
    assert "does not mean there are no movers" in OUTAGE_MESSAGE


def test_chat_tool_passes_real_movers(monkeypatch):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: _Resp(200, _movers("TSLA")))
    result = MarketMoversTool().execute(ExecutionContext(), count=8)
    assert result.ok is True
    assert "TSLA" in result.data


def test_briefing_skips_movers_on_outage(setup, monkeypatch):
    setup["answer"] = _outage()
    monkeypatch.setattr(context_builder, "_fetch_global_news", lambda *a, **k: None)
    monkeypatch.setattr(context_builder, "_fetch_web_snippet", lambda: None)
    movers, _news, _web = context_builder._fetch_market_context(setup["layer"], "2026-12-10", 2)
    assert movers == {}
    assert context_builder._extract_market_focus_rows(movers, 5) == []
