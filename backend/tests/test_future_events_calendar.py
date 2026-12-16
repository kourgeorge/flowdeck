"""Upcoming earnings must come from Ticker.calendar, not only the earnings history.

As of yfinance 0.2.63, get_earnings_dates for AAPL/MSFT/NVDA ends in 2025, so reading
only that left every stock with "no upcoming earnings" and the earnings_upcoming
signal never fired. Ticker.calendar holds the real next date.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from ai_engine.processing.event import future_events_failed, future_events_unavailable
from ai_engine.processing import service
from data_layer.vendors import y_finance

TODAY = datetime.now().date()
SOON = TODAY + timedelta(days=30)


def _history(days):
    idx = pd.DatetimeIndex([pd.Timestamp(TODAY + timedelta(days=d)).tz_localize("America/New_York") for d in days])
    return pd.DataFrame({"EPS Estimate": [1.5] * len(days)}, index=idx)


def _install(monkeypatch, *, calendar, history=None, info=None):
    class FakeTicker:
        def __init__(self, *args, **kwargs):
            self.info = info if info is not None else {"quoteType": "EQUITY"}

        @property
        def calendar(self):
            if isinstance(calendar, Exception):
                raise calendar
            return calendar

        def get_earnings_dates(self, limit=12):
            return history if history is not None else pd.DataFrame()

    monkeypatch.setattr(y_finance.yf, "Ticker", FakeTicker)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)


def test_calendar_date_used_when_history_is_only_past(monkeypatch):
    _install(
        monkeypatch,
        calendar={"Earnings Date": [SOON], "Earnings Average": 2.916},
        history=_history([-400, -300, -200]),
    )
    result = y_finance.get_future_events("abc")
    earnings = [e for e in result["events"] if e["type"] == "earnings"]
    assert earnings == [{
        "date": SOON.isoformat(),
        "type": "earnings",
        "label": "Earnings (EPS est. $2.92)",
        "eps_estimate": 2.916,
    }]


def test_non_numeric_ex_dividend_timestamp_keeps_calendar_earnings(monkeypatch):
    _install(
        monkeypatch,
        calendar={"Earnings Date": [SOON]},
        info={"quoteType": "EQUITY", "exDividendDate": "not-a-timestamp"},
    )
    result = y_finance.get_future_events("abc")
    assert [e for e in result["events"] if e["type"] == "earnings"] == [{
        "date": SOON.isoformat(),
        "type": "earnings",
        "label": "Earnings",
        "eps_estimate": None,
    }]
    assert [e for e in result["events"] if e["type"] == "ex_dividend"] == []


@pytest.mark.parametrize("ex_timestamp", [float("inf"), float("nan"), 10**100])
def test_non_finite_or_out_of_range_ex_dividend_timestamp_keeps_calendar_earnings(monkeypatch, ex_timestamp):
    _install(
        monkeypatch,
        calendar={"Earnings Date": [SOON]},
        info={"quoteType": "EQUITY", "exDividendDate": ex_timestamp},
    )
    result = y_finance.get_future_events("abc")
    assert [e for e in result["events"] if e["type"] == "earnings"] == [{
        "date": SOON.isoformat(),
        "type": "earnings",
        "label": "Earnings",
        "eps_estimate": None,
    }]
    assert [e for e in result["events"] if e["type"] == "ex_dividend"] == []


def test_two_date_calendar_uses_first_and_says_estimate(monkeypatch):
    first = date(TODAY.year + 1, 1, 28)
    last = date(TODAY.year + 1, 2, 1)
    _install(monkeypatch, calendar={"Earnings Date": [first, last], "Earnings Average": 2.916})
    (event,) = y_finance.get_future_events("abc")["events"]
    assert event["date"] == first.isoformat()
    assert event["label"] == "Earnings (est. Jan 28-Feb 1; EPS est. $2.92)"
    assert event["eps_estimate"] == 2.916


def test_past_calendar_date_is_dropped(monkeypatch):
    _install(monkeypatch, calendar={"Earnings Date": [TODAY - timedelta(days=3)]})
    assert y_finance.get_future_events("abc")["events"] == []


def test_estimated_window_in_progress_is_kept(monkeypatch):
    # Yahoo's window has started but not ended: earnings are still upcoming.
    _install(monkeypatch, calendar={"Earnings Date": [TODAY - timedelta(days=1), TODAY + timedelta(days=3)]})
    (event,) = y_finance.get_future_events("abc")["events"]
    assert event["type"] == "earnings"
    assert event["date"] == TODAY.isoformat()
    assert "est." in event["label"]


def test_empty_calendar_falls_back_to_future_history_row(monkeypatch):
    _install(monkeypatch, calendar={}, history=_history([-100, 20]))
    (event,) = y_finance.get_future_events("abc")["events"]
    assert event["date"] == (TODAY + timedelta(days=20)).isoformat()
    assert event["type"] == "earnings"
    assert event["eps_estimate"] == 1.5


@pytest.mark.parametrize("eps", [float("inf"), float("nan")])
def test_history_fallback_non_finite_eps_gives_plain_label(monkeypatch, eps):
    # An inf estimate used to slip through and print "Earnings (EPS est. $inf)".
    history = _history([20])
    history["EPS Estimate"] = [eps]
    _install(monkeypatch, calendar={}, history=history)
    (event,) = y_finance.get_future_events("abc")["events"]
    assert event["eps_estimate"] is None
    assert event["label"] == "Earnings"


def test_calendar_that_raises_gives_unavailable_marker(monkeypatch):
    _install(monkeypatch, calendar=TimeoutError("yahoo timed out"))
    with pytest.raises(RuntimeError, match="earnings"):
        y_finance.get_future_events("abc")

    class Fetcher:
        def get_future_events(self, ticker):
            return y_finance.get_future_events(ticker)

    marker = service.load_future_events(Fetcher(), "ABC")
    assert future_events_failed(marker)
    assert marker["events"] is None and marker["available"] is False
    assert marker.keys() == future_events_unavailable("ABC", "x").keys()


def test_fund_has_no_earnings(monkeypatch):
    _install(
        monkeypatch,
        calendar={"Earnings Date": [SOON], "Earnings Average": 1.0},
        history=_history([10]),
        info={"quoteType": "ETF"},
    )
    result = y_finance.get_future_events("spy")
    assert [e for e in result["events"] if e["type"] == "earnings"] == []
