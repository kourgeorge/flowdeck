"""The 1D intraday chart must show the last real session, not an empty weekend or holiday (T-289).

The old code asked for "yesterday, or Friday on a Monday", so every Sunday it asked for
Saturday and the day after a Monday holiday it asked for the holiday: no bars, an empty
1D chart, and that empty answer was cached.
"""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from data_layer.vendors import y_finance


def _bars(*days: str) -> pd.DataFrame:
    stamps = []
    for day in days:
        stamps += [f"{day} 09:30", f"{day} 12:00", f"{day} 15:55"]
    index = pd.DatetimeIndex(pd.to_datetime(stamps)).tz_localize("America/New_York")
    n = len(index)
    return pd.DataFrame(
        {"Open": [1.0] * n, "High": [2.0] * n, "Low": [0.5] * n, "Close": [1.5] * n, "Volume": [100] * n},
        index=index,
    )


def _setup(monkeypatch, today: dt.date, frame: pd.DataFrame) -> list[dict]:
    calls: list[dict] = []

    class _FakeTicker:
        def __init__(self, *_a, **_k):
            pass

        def history(self, **kwargs):
            calls.append(kwargs)
            return frame

    class _FakeDate(dt.date):
        @classmethod
        def today(cls):
            return today

    monkeypatch.setattr(y_finance.yf, "Ticker", _FakeTicker)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    monkeypatch.setattr(y_finance, "close_orphaned_price_history_session", lambda _t: None)
    monkeypatch.setattr(dt, "date", _FakeDate)
    return calls


def _days(result: dict) -> set[str]:
    return {point["date"][:10] for point in result["data"]}


def test_sunday_shows_friday(monkeypatch):
    calls = _setup(monkeypatch, dt.date(2026, 12, 13), _bars("2026-12-10", "2026-12-11"))
    result = y_finance.get_historical_app_format("aapl", period="1d", interval="5m")
    assert result["count"] > 0
    assert _days(result) == {"2026-12-11"}
    assert calls[0]["interval"] == "5m" and "start" not in calls[0]


def test_tuesday_after_monday_holiday_shows_friday(monkeypatch):
    # Memorial Day 2026 is Monday 25 May; no bars that day.
    _setup(monkeypatch, dt.date(2026, 5, 26), _bars("2026-05-21", "2026-05-22"))
    result = y_finance.get_historical_app_format("AAPL", period="1d", interval="5m")
    assert result["count"] > 0
    assert _days(result) == {"2026-05-22"}


def test_wednesday_shows_tuesday_not_todays_partial_session(monkeypatch):
    _setup(monkeypatch, dt.date(2026, 12, 9), _bars("2026-12-07", "2026-12-08", "2026-12-09"))
    result = y_finance.get_historical_app_format("AAPL", period="1d", interval="5m")
    assert _days(result) == {"2026-12-08"}
    assert result["count"] == 3


def test_no_earlier_session_is_empty(monkeypatch):
    _setup(monkeypatch, dt.date(2026, 12, 9), _bars("2026-12-09"))
    result = y_finance.get_historical_app_format("AAPL", period="1d", interval="5m")
    assert result["data"] == [] and result["count"] == 0


def test_outage_still_raises(monkeypatch):
    _setup(monkeypatch, dt.date(2026, 12, 13), pd.DataFrame())

    def down(self, **kwargs):
        raise ConnectionError("Failed to connect to query2.finance.yahoo.com")

    monkeypatch.setattr(y_finance.yf.Ticker, "history", down)
    with pytest.raises(y_finance.FundamentalsProviderUnavailable):
        y_finance.get_historical_app_format("AAPL", period="1d", interval="5m")
