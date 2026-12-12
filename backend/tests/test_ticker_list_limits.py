"""The public tickers= list routes cap, clean and check their input (T-319).

Before the fix one logged-out request with 2000 made-up symbols sent all 2000
to the quote, company-profile and event-summary loaders (thousands of Yahoo
calls, the 4 shared warm-up threads tied up), and '' or '<SCRIPT>' went through
too. Now: at most 100 distinct symbols, each matching the analyses/start
pattern, else 422 before any loader runs.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import tickers

PREFIX = tickers.router.prefix
ROUTES = ["/widgets", "/event-summaries", "/events-batch"]


@pytest.fixture
def env(monkeypatch):
    gw = MagicMock()
    gw.get_quotes_batch.return_value = {}
    gw.get_company_info_batch.return_value = {}
    gw.get_latest_widget_data_for_tickers.return_value = {}
    monkeypatch.setattr(tickers, "get_data_gateway", lambda: gw)

    summary_calls: list[str] = []

    def _fake_summary(_gw, ticker, as_of_date=None):
        summary_calls.append(ticker)
        return None

    cached_calls: list[str] = []

    def _fake_cached(ticker, as_of_date=None):
        cached_calls.append(ticker)
        return None

    monkeypatch.setattr(tickers, "get_ticker_event_summary", _fake_summary)
    monkeypatch.setattr(tickers, "get_cached_ticker_event_summary", _fake_cached)
    monkeypatch.setattr(tickers, "warm_ticker_event_summary_async", lambda *a, **k: None)

    app = FastAPI()
    app.include_router(tickers.router)
    client = TestClient(app)
    return client, gw, summary_calls, cached_calls


def _no_loader_called(gw, summary_calls, cached_calls):
    assert not gw.get_quotes_batch.called
    assert not gw.get_company_info_batch.called
    assert not gw.get_latest_widget_data_for_tickers.called
    assert summary_calls == []
    assert cached_calls == []


def _symbols(n: int) -> str:
    return ",".join(f"T{i}" for i in range(n))


@pytest.mark.parametrize("route", ROUTES)
def test_101_distinct_tickers_refused_before_any_loader(env, route):
    client, gw, summary_calls, cached_calls = env
    r = client.get(f"{PREFIX}{route}", params={"tickers": _symbols(101)})
    assert r.status_code == 422
    assert r.json() == {"detail": "At most 100 tickers per request"}
    _no_loader_called(gw, summary_calls, cached_calls)


@pytest.mark.parametrize("route", ROUTES)
def test_100_tickers_allowed(env, route):
    client, _, _, _ = env
    r = client.get(f"{PREFIX}{route}", params={"tickers": _symbols(100)})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("route", ROUTES)
def test_duplicates_do_not_count_toward_limit(env, route):
    client, _, _, _ = env
    # 100 distinct plus each repeated in lower case: still 100.
    many = _symbols(100) + "," + _symbols(100).lower()
    r = client.get(f"{PREFIX}{route}", params={"tickers": many})
    assert r.status_code == 200, r.text


def test_widgets_dedupes_and_drops_empties(env):
    client, gw, _, cached_calls = env
    r = client.get(f"{PREFIX}/widgets", params={"tickers": "AAPL,,aapl, AAPL"})
    assert r.status_code == 200, r.text
    gw.get_quotes_batch.assert_called_once_with(["AAPL"])
    gw.get_company_info_batch.assert_called_once_with(["AAPL"])
    assert cached_calls == ["AAPL"]


@pytest.mark.parametrize("route", ["/event-summaries", "/events-batch"])
def test_event_routes_dedupe_and_drop_empties(env, route):
    client, _, summary_calls, _ = env
    r = client.get(f"{PREFIX}{route}", params={"tickers": "AAPL,,aapl, AAPL"})
    assert r.status_code == 200, r.text
    assert summary_calls == ["AAPL"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("bad", ["<SCRIPT>", "AAPL,<script>", "A" * 33, "AA PL", "../ETC"])
def test_bad_symbol_refused(env, route, bad):
    client, gw, summary_calls, cached_calls = env
    r = client.get(f"{PREFIX}{route}", params={"tickers": bad})
    assert r.status_code == 422
    assert r.json()["detail"].startswith("Invalid ticker symbol")
    _no_loader_called(gw, summary_calls, cached_calls)


def test_bad_symbol_named_in_error(env):
    client, _, _, _ = env
    r = client.get(f"{PREFIX}/event-summaries", params={"tickers": "AAPL,<SCRIPT>"})
    assert r.status_code == 422
    assert "<SCRIPT>" in r.json()["detail"]


@pytest.mark.parametrize("route", ROUTES)
def test_normal_list_still_works(env, route):
    client, _, summary_calls, cached_calls = env
    r = client.get(f"{PREFIX}{route}", params={"tickers": "AAPL,msft,BRK.B,^GSPC,BTC-USD"})
    assert r.status_code == 200, r.text
    expected = ["AAPL", "MSFT", "BRK.B", "^GSPC", "BTC-USD"]
    if route == "/widgets":
        assert cached_calls == expected
    else:
        assert sorted(summary_calls) == sorted(expected)


def test_widgets_only_commas_returns_empty_not_default_list(env):
    client, gw, _, _ = env
    r = client.get(f"{PREFIX}/widgets", params={"tickers": ", ,"})
    assert r.status_code == 200
    assert r.json()["widgets"] == []
    assert not gw.get_quotes_batch.called


def test_widgets_without_tickers_unaffected(env):
    client, gw, _, _ = env
    r = client.get(f"{PREFIX}/widgets", params={"include_events": "false"})
    assert r.status_code == 200, r.text
    assert gw.get_quotes_batch.called
