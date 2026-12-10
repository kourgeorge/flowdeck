"""A Yahoo failure on future events must read as "unavailable", not "nothing coming up".

get_future_events used to swallow every error and return {"events": [], "count": 0}.
market.py cached that for an hour, so a single Yahoo timeout hid the ticker page's
Upcoming Events, dropped earnings_upcoming from the event score while the summary still
said available, and told the Daily Brief there were no events.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_engine.briefing_agent.context_builder import _load_future_events
from ai_engine.processing import service
from data_layer import market
from data_layer.vendors import y_finance
from routers.data_api import router as data_router
from services import data_cache


def _raising_ticker(monkeypatch):
    calls = {"n": 0}

    def boom(*args, **kwargs):
        calls["n"] += 1
        raise TimeoutError("yahoo timed out")

    monkeypatch.setattr(y_finance.yf, "Ticker", boom)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    return calls


def _empty_calendar_ticker(monkeypatch):
    class FakeTicker:
        def __init__(self, *args, **kwargs):
            self.info = {"quoteType": "EQUITY"}
            self.calendar = {}

        def get_earnings_dates(self, limit=12):
            return pd.DataFrame()

    monkeypatch.setattr(y_finance.yf, "Ticker", FakeTicker)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)


def test_get_future_events_raises_when_yahoo_fails(monkeypatch):
    _raising_ticker(monkeypatch)
    with pytest.raises(RuntimeError, match="could not be loaded"):
        y_finance.get_future_events("abc")


def test_get_future_events_raises_when_earnings_dates_fail(monkeypatch):
    class FakeTicker:
        def __init__(self, *args, **kwargs):
            self.info = {"quoteType": "EQUITY"}
            self.calendar = {}

        def get_earnings_dates(self, limit=12):
            raise TimeoutError("yahoo timed out")

    monkeypatch.setattr(y_finance.yf, "Ticker", FakeTicker)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    with pytest.raises(RuntimeError, match="earnings"):
        y_finance.get_future_events("abc")


def test_real_empty_calendar_is_empty_list_with_no_error(monkeypatch):
    _empty_calendar_ticker(monkeypatch)
    result = y_finance.get_future_events("abc")
    assert result == {"ticker": "ABC", "events": [], "count": 0}


@pytest.fixture
def fresh_cache(monkeypatch):
    import config

    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    original = data_cache._store
    data_cache._store = data_cache._TTLStore(maxsize=128)
    data_cache.clear_cache()
    yield
    data_cache.clear_cache()
    data_cache._store = original


def test_failure_is_not_cached_and_next_call_retries(monkeypatch, fresh_cache):
    calls = _raising_ticker(monkeypatch)
    layer = market.MarketDataLayer()
    with pytest.raises(RuntimeError):
        layer.get_future_events("ABC")
    with pytest.raises(RuntimeError):
        layer.get_future_events("ABC")
    assert calls["n"] == 2

    # Once Yahoo answers, the real (empty) calendar comes back and is cached.
    _empty_calendar_ticker(monkeypatch)
    assert layer.get_future_events("ABC")["events"] == []


def test_api_returns_error_and_null_events_on_failure():
    app = FastAPI()
    app.include_router(data_router)
    gw = MagicMock()
    gw.get_quote.return_value = {"current_price": 100.0}
    gw.get_future_events.side_effect = RuntimeError("Upcoming events could not be loaded: TimeoutError")

    with patch("routers.data_api.get_data_gateway", return_value=gw):
        response = TestClient(app).get("/api/data/future-events/ABC")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["events"] is None
    assert body["available"] is False
    assert "could not be loaded" in body["error"]


def _bars(n: int = 60):
    start = date(2026, 1, 1)
    return [
        {
            "date": (start + timedelta(days=i)).isoformat(),
            "open": 100.0,
            "high": 100.5,
            "low": 99.5,
            "close": 100.0 + (i % 2) * 0.1,
            "volume": 1_000_000,
        }
        for i in range(n)
    ]


class _Fetcher:
    def __init__(self, future_events_error: bool):
        self.future_events_error = future_events_error
        self.future_calls = 0

    def get_historical(self, ticker, period, interval):
        return {"data": _bars()}

    def get_future_events(self, ticker):
        self.future_calls += 1
        if self.future_events_error:
            raise RuntimeError("Upcoming events could not be loaded: TimeoutError")
        return {"ticker": ticker, "events": [], "count": 0}

    def get_insider_transactions(self, ticker, limit):
        return {}


def _dict_cache(monkeypatch):
    store = {}

    def get_or_set(namespace, *, parts, ttl_seconds, fetch_fn, version):
        key = ":".join([namespace, version, *(str(p) for p in parts)])
        if key not in store:
            store[key] = fetch_fn()
        return store[key]

    monkeypatch.setattr(
        service,
        "_cache",
        {
            "get_or_set": get_or_set,
            "get_cached_raw": store.get,
            "make_cache_key": lambda ns, *parts, version: ":".join([ns, version, *(str(p) for p in parts)]),
            "ttl_seconds": 600,
        },
    )
    return store


def test_event_summary_flags_missing_earnings_and_is_not_cached(monkeypatch):
    store = _dict_cache(monkeypatch)
    fetcher = _Fetcher(future_events_error=True)
    as_of = (date(2026, 1, 1) + timedelta(days=59)).isoformat()

    summary = service.get_ticker_event_summary(fetcher, "ABC", as_of_date=as_of)

    assert summary.available is True
    assert summary.event_score is not None
    assert summary.earnings_data_unavailable is True
    assert summary.warnings and "earnings" in summary.warnings[0].lower()
    assert "earnings_upcoming" not in [e.event_type for e in summary.events]
    assert store == {}

    service.get_ticker_event_summary(fetcher, "ABC", as_of_date=as_of)
    assert fetcher.future_calls == 2


def test_event_summary_with_real_empty_calendar_has_no_flag(monkeypatch):
    store = _dict_cache(monkeypatch)
    fetcher = _Fetcher(future_events_error=False)
    as_of = (date(2026, 1, 1) + timedelta(days=59)).isoformat()

    summary = service.get_ticker_event_summary(fetcher, "ABC", as_of_date=as_of)

    assert summary.available is True
    assert summary.earnings_data_unavailable is False
    assert summary.warnings == []
    assert len(store) == 1


def test_brief_context_marks_future_events_unavailable():
    out = _load_future_events(_Fetcher(future_events_error=True), ["ABC"])
    payload = out["ABC"]
    assert payload["events"] is None
    assert payload["available"] is False
    assert "unavailable" in payload["error"].lower()

    # The preloaded failure marker flows into the summary as the same flag.
    summary = service.get_ticker_event_summary(
        _Fetcher(future_events_error=False),
        "ABC",
        as_of_date=datetime(2026, 3, 1).strftime("%Y-%m-%d"),
        bars=_bars(),
        future_events=payload,
        insider_transactions={},
        rsi_data={},
    )
    assert summary.earnings_data_unavailable is True


def test_every_loader_builds_the_same_failure_marker():
    # The service loader, the brief context and the API route used to hand-write this
    # marker separately; future_events_failed() only works if they all match it.
    from ai_engine.processing.event import future_events_failed, future_events_unavailable

    exc = RuntimeError("Upcoming events could not be loaded: TimeoutError")
    expected = future_events_unavailable("ABC", exc)
    assert expected == {
        "ticker": "ABC",
        "events": None,
        "count": None,
        "available": False,
        "error": "Upcoming events unavailable: RuntimeError: Upcoming events could not be loaded: TimeoutError",
    }
    assert future_events_failed(expected)
    assert future_events_unavailable("ABC", "boom")["error"] == "Upcoming events unavailable: boom"

    fetcher = _Fetcher(future_events_error=True)
    assert service.load_future_events(fetcher, "ABC") == expected
    assert _load_future_events(fetcher, ["ABC"]) == {"ABC": expected}

    app = FastAPI()
    app.include_router(data_router)
    gw = MagicMock()
    gw.get_quote.return_value = {"current_price": 100.0}
    gw.get_future_events.side_effect = exc
    with patch("routers.data_api.get_data_gateway", return_value=gw):
        body = TestClient(app).get("/api/data/future-events/abc").json()
    assert body == expected


def test_successful_reply_has_available_true_fresh_and_cached(monkeypatch, fresh_cache):
    _empty_calendar_ticker(monkeypatch)
    layer = market.MarketDataLayer()
    fresh = layer.get_future_events("ABC")
    assert fresh["available"] is True

    # A payload cached before the field existed still comes back with it.
    data_cache.clear_cache()
    calls = {"n": 0}

    def old_payload(ticker):
        calls["n"] += 1
        return {"ticker": "ABC", "events": [], "count": 0}

    monkeypatch.setattr(market, "yf_get_future_events", old_payload)
    assert layer.get_future_events("ABC")["available"] is True
    cached = layer.get_future_events("ABC")
    assert cached["available"] is True
    assert calls["n"] == 1


def test_api_success_has_available_true_and_marker_stays_false():
    from ai_engine.processing.event import future_events_unavailable

    app = FastAPI()
    app.include_router(data_router)
    gw = MagicMock()
    gw.get_quote.return_value = {"current_price": 100.0}
    gw.get_future_events.return_value = {"ticker": "ABC", "events": [], "count": 0}
    with patch("routers.data_api.get_data_gateway", return_value=gw):
        body = TestClient(app).get("/api/data/future-events/ABC").json()
    assert body == {"ticker": "ABC", "events": [], "count": 0, "available": True}

    marker = future_events_unavailable("ABC", "boom")
    gw.get_future_events.return_value = marker
    with patch("routers.data_api.get_data_gateway", return_value=gw):
        body = TestClient(app).get("/api/data/future-events/ABC").json()
    assert body["available"] is False
    assert body == marker
