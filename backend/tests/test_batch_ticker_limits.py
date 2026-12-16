"""Batch data routes refuse more than 50 tickers instead of dropping the rest (T-508).

/api/data/news/batch, its NDJSON stream and POST /api/data/reports/batch kept the
first 50 tickers and answered 200, so ticker 51+ was missing with no sign. They now
clean the list (strip, upper-case, drop blanks and repeats) and answer 422 when more
than 50 remain or a symbol is invalid.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.data_api as data_api
from auth import get_current_user
from routers.data_api import router as data_router


class _FakeGateway:
    def __init__(self):
        self.news_batch_calls = []
        self.news_calls = []
        self.report_calls = []

    def get_news_batch(self, tickers, lookback_days=7):
        self.news_batch_calls.append(list(tickers))
        return {"articles": [], "count": 0}

    def get_news(self, ticker, lookback_days=7):
        self.news_calls.append(ticker)
        return {"articles": []}

    def get_latest_execution_for_ticker(self, ticker):
        self.report_calls.append(ticker)
        return None


@pytest.fixture
def gw(monkeypatch):
    fake = _FakeGateway()
    monkeypatch.setattr(data_api, "_gateway", lambda: fake)
    return fake


@pytest.fixture
def client(gw):
    app = FastAPI()
    app.include_router(data_router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, is_admin=False)
    return TestClient(app)


def _distinct(n):
    return [f"T{i}" for i in range(n)]


def _call(client, route, tickers):
    if route == "reports":
        return client.post("/api/data/reports/batch", json={"tickers": tickers})
    path = "/api/data/news/batch" if route == "news" else "/api/data/news/batch/stream"
    return client.get(path, params={"tickers": ",".join(tickers)})


ROUTES = ["news", "stream", "reports"]


@pytest.mark.parametrize("route", ROUTES)
def test_51_distinct_tickers_is_422(client, gw, route):
    resp = _call(client, route, _distinct(51))
    assert resp.status_code == 422
    assert resp.json() == {"detail": "At most 50 tickers per request"}
    assert gw.news_batch_calls == gw.news_calls == gw.report_calls == []


@pytest.mark.parametrize("route", ROUTES)
def test_51_entries_reducing_to_50_is_200(client, gw, route):
    # One lower-case repeat with padding, plus a blank: 52 items, 50 distinct.
    items = _distinct(50) + [" t0 ", ""]
    resp = _call(client, route, items)
    assert resp.status_code == 200
    expected = _distinct(50)
    if route == "news":
        assert gw.news_batch_calls == [expected]
    elif route == "stream":
        lines = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
        assert lines[-1]["completed"] is True
        assert lines[-1]["total_tickers"] == 50
        assert sorted(gw.news_calls) == sorted(expected)
    else:
        assert list(resp.json()["tickers"]) == expected


@pytest.mark.parametrize("route", ROUTES)
def test_bad_symbol_is_422(client, gw, route):
    resp = _call(client, route, ["AAPL", "<script>"])
    assert resp.status_code == 422
    assert resp.json() == {"detail": "Invalid ticker symbol: '<SCRIPT>'"}
    assert gw.news_batch_calls == gw.news_calls == gw.report_calls == []


def test_openapi_names_the_422():
    app = FastAPI()
    app.include_router(data_router)
    paths = app.openapi()["paths"]
    for path, method in (
        ("/api/data/news/batch", "get"),
        ("/api/data/news/batch/stream", "get"),
        ("/api/data/reports/batch", "post"),
    ):
        resp_422 = paths[path][method]["responses"]["422"]
        examples = resp_422["content"]["application/json"]["examples"]
        assert examples["too_many"]["value"] == {"detail": "At most 50 tickers per request"}
