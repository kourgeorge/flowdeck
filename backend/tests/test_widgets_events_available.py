from __future__ import annotations

from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers.tickers import router as tickers_router

app = FastAPI()
app.include_router(tickers_router)

_QUOTE = {
    "ticker": "AAPL",
    "current_price": 100.0,
    "daily_change": 1.0,
    "daily_change_percent": 1.0,
    "previous_close": 99.0,
    "market_status": "REGULAR",
    "currency": "USD",
}


def _get_widget(cached, include_events="true"):
    gw = MagicMock()
    gw.get_quotes_batch.return_value = {"AAPL": _QUOTE}
    gw.get_company_info_batch.return_value = {"AAPL": {"name": "Apple Inc."}}
    gw.get_latest_widget_data_for_tickers.return_value = {}
    cache_patch = (
        patch("routers.tickers.get_cached_ticker_event_summary", side_effect=cached)
        if isinstance(cached, Exception)
        else patch("routers.tickers.get_cached_ticker_event_summary", return_value=cached)
    )
    with patch("routers.tickers.get_data_gateway", return_value=gw), cache_patch, patch(
        "routers.tickers.warm_ticker_event_summary_async", return_value=True
    ):
        resp = TestClient(app).get(
            "/api/tickers/widgets",
            params={"tickers": "AAPL", "include_events": include_events},
        )
    assert resp.status_code == 200, resp.text
    return resp.json()["widgets"][0]


def test_cache_miss_is_loading_not_unavailable():
    w = _get_widget(None)
    assert w["events_available"] is None
    assert w["events_error"] is None


def test_events_disabled_has_no_flag():
    w = _get_widget(None, include_events="false")
    assert w["events_available"] is None


def test_unavailable_summary_reports_false_with_error():
    summary = MagicMock()
    summary.available = False
    summary.error = "No price history"
    w = _get_widget(summary)
    assert w["events_available"] is False
    assert w["events_error"] == "Event data unavailable."
    assert w["event_count"] is None
    assert w["dominant_events"] is None


def test_raising_summary_reports_false_with_fixed_message():
    w = _get_widget(RuntimeError("secret internal detail"))
    assert w["events_available"] is False
    assert "secret" not in w["events_error"]


def test_good_summary_reports_true():
    summary = MagicMock()
    summary.available = True
    summary.dominant_events = ["volume_spike"]
    summary.event_count = 1
    w = _get_widget(summary)
    assert w["events_available"] is True
    assert w["events_error"] is None
    assert w["event_count"] == 1


_LEAK = "HTTPError: http://info-service:8001/prices"


def test_widgets_hides_raw_summary_error():
    summary = MagicMock()
    summary.available = False
    summary.error = _LEAK
    w = _get_widget(summary)
    assert "info-service" not in str(w)
    assert w["events_error"] == "Event data unavailable."


def test_event_summaries_hides_raw_summary_error():
    summary = MagicMock()
    summary.available = False
    summary.error = _LEAK
    with patch("routers.tickers.get_data_gateway", return_value=MagicMock()), patch(
        "routers.tickers.get_ticker_event_summary", return_value=summary
    ):
        resp = TestClient(app).get("/api/tickers/event-summaries", params={"tickers": "AAPL"})
    assert resp.status_code == 200, resp.text
    assert "info-service" not in resp.text
    assert resp.json()["summaries"]["AAPL"]["error"] == "Event data unavailable."
