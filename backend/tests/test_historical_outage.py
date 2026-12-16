"""A Yahoo outage on chart history must answer 503 and not be cached (T-274).

get_historical_app_format called history() without raise_errors and turned any error into
{"data": [], "count": 0}; the data layer cached that for 15 min and /api/data/historical
answered 200, so charts, the event score, watchlist updates and the briefing saw "no bars".
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from data_layer.vendors import yfinance_fundamentals, yfinance_news_events, yfinance_quotes
import yfinance.cache
import yfinance.data
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import config
import routers.data_api as data_api
from data_layer import market
from database import Base
from models.db_models import Subscription, User, WatchlistUpdate


def test_yahoo_vendor_domain_import_surface():
    from data_layer.vendors import y_finance

    assert yfinance_quotes.SUPPORTED_INDICATORS is y_finance.SUPPORTED_INDICATORS
    assert yfinance_fundamentals.FundamentalsProviderUnavailable is y_finance.FundamentalsProviderUnavailable
    assert yfinance_news_events.get_future_events is not None


def test_domain_module_respects_facade_session_patch(monkeypatch):
    from data_layer.vendors import y_finance

    sessions = []

    class FakeTicker:
        def __init__(self, _ticker, session):
            sessions.append(session)

        @property
        def info(self):
            return {"quoteType": "ETF"}

    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    monkeypatch.setattr(y_finance.yf, "Ticker", FakeTicker)

    yfinance_news_events.get_future_events("spy")

    assert sessions == [None]


def test_fundamentals_domain_implementation_is_independent_of_facade(monkeypatch):
    from data_layer.vendors import y_finance, yfinance_fundamentals

    class FakeTicker:
        info = {"longName": "Actual Company", "sector": "Technology"}

        def __init__(self, _ticker, session):
            assert session is None

    monkeypatch.setattr(y_finance, "get_company_info", lambda _ticker: {"marker": True})
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    monkeypatch.setattr(yfinance_fundamentals.yf, "Ticker", FakeTicker)

    assert yfinance_fundamentals.get_company_info("TEST")["name"] == "Actual Company"


def test_domain_module_respects_facade_cleanup_patch(monkeypatch):
    from data_layer.vendors import y_finance, yfinance_quotes

    cleaned = []
    ticker = object()

    monkeypatch.setattr(
        y_finance,
        "close_orphaned_price_history_session",
        lambda value: cleaned.append(value),
    )

    yfinance_quotes._close_orphaned_price_history_session(ticker)

    assert cleaned == [ticker]


from routers.data_api import router as data_router
from services import data_cache
from services import watchlist_update_service as service


class _NoTzCache:
    def lookup(self, _ticker):
        return None

    def store(self, _ticker, _tz):
        pass


class _YahooResp:
    def __init__(self, body, status=200):
        self.status_code = status
        self._body = body
        self.text = "{}"

    def json(self):
        return self._body


# Yahoo answered, but there are no prices in the range.
_EMPTY_CHART = {
    "chart": {
        "result": [{"meta": {"exchangeTimezoneName": "America/New_York"}, "indicators": {"quote": [{}]}}],
        "error": None,
    }
}


def _yahoo(monkeypatch, answer):
    calls = {"n": 0}

    def get(self, url, params=None, timeout=30):
        calls["n"] += 1
        return answer(url, params)

    monkeypatch.setattr(yfinance.data.YfData, "get", get)
    monkeypatch.setattr(yfinance.cache, "get_tz_cache", lambda: _NoTzCache())
    return calls


def _down(url, params):
    raise ConnectionError("Failed to connect to query2.finance.yahoo.com")


@pytest.fixture
def layer(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", True)
    original = data_cache._store
    data_cache._store = data_cache._TTLStore(maxsize=128)
    data_cache.clear_cache()
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    yield layer
    data_cache.clear_cache()
    data_cache._store = original


@pytest.fixture
def client(monkeypatch, layer):
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


def test_outage_answers_503_and_is_not_cached(monkeypatch, client):
    calls = _yahoo(monkeypatch, _down)
    resp = client.get("/api/data/historical/AAPL")
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "30"
    assert resp.json() == {"detail": "Market data provider unavailable, try again shortly"}

    first_calls = calls["n"]
    assert first_calls >= 1
    resp = client.get("/api/data/historical/AAPL")
    assert resp.status_code == 503
    assert calls["n"] > first_calls  # tried Yahoo again: the failure was not cached


def test_yahoo_5xx_answers_503(monkeypatch, client):
    _yahoo(monkeypatch, lambda url, params: _YahooResp({"status_code": 500}, status=500))
    resp = client.get("/api/data/historical/AAPL")
    assert resp.status_code == 503, resp.text


def test_intraday_last_trading_day_outage_raises(monkeypatch):
    """The 1d/intraday branch asks by start/end instead of period; it shares the outage check."""
    from data_layer.vendors import y_finance

    _yahoo(monkeypatch, _down)
    with pytest.raises(y_finance.FundamentalsProviderUnavailable):
        y_finance.get_historical_app_format("AAPL", period="1d", interval="5m")


def test_empty_range_is_count_zero_and_cached(monkeypatch, client):
    calls = _yahoo(monkeypatch, lambda url, params: _YahooResp(_EMPTY_CHART))
    resp = client.get("/api/data/historical/ZZZZ")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["data"] == [] and body["count"] == 0

    first_calls = calls["n"]
    resp = client.get("/api/data/historical/ZZZZ")
    assert resp.status_code == 200
    assert resp.json()["count"] == 0
    assert calls["n"] == first_calls  # served from the cache


def test_watchlist_update_on_outage_stays_retryable(monkeypatch, layer):
    """An outage must fail the row for a later retry, not skip the ticker as having no history."""
    _yahoo(monkeypatch, _down)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(User(id=1, email="one@example.invalid"))
    db.add(Subscription(user_id=1, ticker="AAPL", email_updates=True))
    db.commit()
    monkeypatch.setenv("DIGEST_DEFAULT_TIMEZONE", "UTC")
    now = datetime(2026, 10, 6, 8, 5, tzinfo=timezone.utc)

    def researcher(*_a, **_k):
        raise AssertionError("must not research on an outage")

    def sender(*_a, **_k):
        raise AssertionError("must not send on an outage")

    try:
        result = service.run_watchlist_updates(
            db, now=now, gateway=layer, researcher=researcher, sender=sender)
        assert result["failed"] == 1
        row = db.query(WatchlistUpdate).one()
        assert row.status == "failed"
        assert row.available_at is not None  # scheduled for a retry
    finally:
        db.close()
        engine.dispose()
