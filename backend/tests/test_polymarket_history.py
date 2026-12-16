"""Market history comes from the CLOB prices-history endpoint (T-411).

It used to call Gamma's /markets/{id}/history, which Polymarket doesn't have,
so GET /api/polymarket/market/{id}/history answered 404 for every market.
"""

import asyncio
from datetime import datetime, timezone

import httpx
import pytest
import requests
from fastapi import FastAPI

from auth import get_current_user_optional
from backend.data_layer.vendors import polymarket_vendor
from routers import polymarket as polymarket_router

GAMMA = polymarket_vendor.POLYMARKET_API_BASE_URL
CLOB = polymarket_vendor.POLYMARKET_CLOB_API_URL


class _Response:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self.headers = {}
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self):
        return self._payload


class _Session:
    def __init__(self, handler, calls):
        self.handler = handler
        self.calls = calls

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        return self.handler(url, params or {})


def _patch_http(monkeypatch, handler):
    calls = []
    monkeypatch.setattr(polymarket_vendor, "_get_session", lambda: _Session(handler, calls))
    return calls


def _gamma_then_clob(market, history_payload):
    def handler(url, params):
        if url == f"{GAMMA}/markets/123":
            return _Response(market)
        if url.startswith(GAMMA):
            return _Response({"error": "not found"}, status_code=404)
        if url == f"{CLOB}/prices-history":
            return _Response(history_payload)
        raise AssertionError(f"unexpected URL {url}")
    return handler


def _ts(day):
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def test_calls_prices_history_with_yes_token_and_unix_range(monkeypatch):
    market = {"id": "123", "clobTokenIds": '["111", "222"]'}
    calls = _patch_http(monkeypatch, _gamma_then_clob(market, {"history": []}))

    polymarket_vendor.get_market_history("123", start_date="2026-01-01", end_date="2026-01-10")

    assert calls[0][0] == f"{GAMMA}/markets/123"
    assert len(calls) == 2
    url, params = calls[1]
    assert url == f"{CLOB}/prices-history"
    assert params == {
        "market": "111",
        "startTs": _ts("2026-01-01"),
        "endTs": _ts("2026-01-11"),  # end date is inclusive
        "fidelity": 1440,
    }


def test_long_range_is_split_into_windows_of_at_most_14_days(monkeypatch):
    # Reported CLOB limit: a startTs/endTs window over 15 days answers 400.
    market = {"id": "123", "clobTokenIds": '["111"]'}
    calls = _patch_http(monkeypatch, _gamma_then_clob(market, {"history": []}))

    polymarket_vendor.get_market_history("123", start_date="2026-01-01", end_date="2026-01-31")

    windows = [(p["startTs"], p["endTs"]) for u, p in calls[1:]]
    assert all(u == f"{CLOB}/prices-history" for u, _ in calls[1:])
    assert windows[0][0] == _ts("2026-01-01")
    assert windows[-1][1] == _ts("2026-02-01")
    assert all(b - a <= 14 * 86400 for a, b in windows)
    assert all(windows[i][1] == windows[i + 1][0] for i in range(len(windows) - 1))
    assert len(windows) == 3


def test_points_are_sorted_deduped_and_bad_values_skipped(monkeypatch):
    market = {"id": "123", "clobTokenIds": '["111"]'}
    payload = {"history": [
        {"t": 1767312000, "p": 0.5},
        {"t": 1767225600, "p": 0.42},
        {"t": 1767225600, "p": 0.42},
        {"t": 1e20, "p": 0.5},
        {"t": 1767398400, "p": "nan"},
        {"t": 1767398400, "p": "inf"},
        {"t": None, "p": 0.3},
    ]}
    _patch_http(monkeypatch, _gamma_then_clob(market, payload))

    history = polymarket_vendor.get_market_history("123", start_date="2026-01-01", end_date="2026-01-03")

    assert history == [
        {"timestamp": "2026-01-01T00:00:00+00:00", "probability": 0.42},
        {"timestamp": "2026-01-02T00:00:00+00:00", "probability": 0.5},
    ]


def test_unexpected_answer_shape_is_503(monkeypatch):
    market = {"id": "123", "clobTokenIds": '["111"]'}
    resp = _get(monkeypatch, _gamma_then_clob(market, {"oops": 1}), "/api/polymarket/market/123/history")
    assert resp.status_code == 503


def test_maps_points_to_timestamp_and_probability(monkeypatch):
    market = {"id": "123", "clobTokenIds": ["111", "222"]}
    payload = {"history": [{"t": 1767225600, "p": 0.42}, {"t": 1767312000, "p": "0.5"}, {"t": "x"}]}
    _patch_http(monkeypatch, _gamma_then_clob(market, payload))

    history = polymarket_vendor.get_market_history("123", start_date="2026-01-01", end_date="2026-01-02")

    assert history == [
        {"timestamp": "2026-01-01T00:00:00+00:00", "probability": 0.42},
        {"timestamp": "2026-01-02T00:00:00+00:00", "probability": 0.5},
    ]


def _client(monkeypatch, handler):
    _patch_http(monkeypatch, handler)
    app = FastAPI()
    app.include_router(polymarket_router.router)
    app.dependency_overrides[get_current_user_optional] = lambda: None
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _get(monkeypatch, handler, path):
    async def call():
        async with _client(monkeypatch, handler) as client:
            return await client.get(path)
    return asyncio.run(call())


def test_route_returns_mapped_history(monkeypatch):
    market = {"id": "123", "clobTokenIds": '["111"]'}
    payload = {"history": [{"t": 1767225600, "p": 0.42}]}
    resp = _get(monkeypatch, _gamma_then_clob(market, payload), "/api/polymarket/market/123/history?days=7")
    assert resp.status_code == 200
    assert resp.json()["history"] == [{"timestamp": "2026-01-01T00:00:00+00:00", "probability": 0.42}]


@pytest.mark.parametrize("tokens", [None, "", "[]", "not json"])
def test_missing_clob_token_is_honest_404(monkeypatch, tokens):
    market = {"id": "123"}
    if tokens is not None:
        market["clobTokenIds"] = tokens
    calls = []

    def handler(url, params):
        calls.append(url)
        return _gamma_then_clob(market, {"history": []})(url, params)

    resp = _get(monkeypatch, handler, "/api/polymarket/market/123/history")
    assert resp.status_code == 404
    assert resp.json() == {"detail": polymarket_router.POLYMARKET_HISTORY_NOT_FOUND_DETAIL}
    assert not any("prices-history" in u for u in calls)


def test_unknown_market_is_404(monkeypatch):
    resp = _get(monkeypatch, _gamma_then_clob({}, {"history": []}), "/api/polymarket/market/999/history")
    assert resp.status_code == 404


@pytest.mark.parametrize("failing_host", [GAMMA, CLOB])
def test_outage_is_503(monkeypatch, failing_host):
    market = {"id": "123", "clobTokenIds": '["111"]'}
    ok = _gamma_then_clob(market, {"history": []})

    def handler(url, params):
        if url.startswith(failing_host):
            raise requests.exceptions.ConnectionError("connection refused")
        return ok(url, params)

    resp = _get(monkeypatch, handler, "/api/polymarket/market/123/history")
    assert resp.status_code == 503
    assert resp.json() == {"detail": polymarket_router.POLYMARKET_UNAVAILABLE_DETAIL}
    assert "Retry-After" in resp.headers
