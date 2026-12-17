"""Weekly brief span return: measured from the last close on or before
digest_date - 7 calendar days, not from 7 price bars back (T-546).

Counting 7 bars back reached ~9-11 calendar days, so the weekly change_pct shown
on the brief overstated the week's move.
"""

from datetime import date, timedelta

import pytest

from ai_engine.briefing_agent import runner
from ai_engine.briefing_agent.context_builder import _compute_returns_and_abnormal


def _weekday_bars(start: date, closes, skip=()):
    """One bar per weekday from start, skipping dates in `skip` (holidays)."""
    bars = []
    d = start
    it = iter(closes)
    while True:
        if d.weekday() < 5 and d not in skip:
            try:
                c = next(it)
            except StopIteration:
                return bars
            bars.append({"date": d.isoformat(), "close": c})
        d += timedelta(days=1)


def _span(bars, **kwargs):
    _, _, span, _ = _compute_returns_and_abnormal({"T": bars}, ["T"], span_trading_days=7, **kwargs)
    return span["T"]


def test_weekly_span_uses_close_from_seven_calendar_days_before():
    # Mon 2026-11-30 .. Fri 2026-12-18: 15 weekday closes 100..114.
    bars = _weekday_bars(date(2026, 11, 30), [float(c) for c in range(100, 115)])
    assert bars[-1]["date"] == "2026-12-18"
    start = (date(2026, 12, 18) - timedelta(days=7)).isoformat()  # Fri 2026-12-11 -> close 109
    r = _span(bars, span_start_date=start)
    assert r == pytest.approx((114 - 109) / 109 * 100)
    assert round(r, 3) == 4.587


def test_weekly_span_with_holiday_starts_at_last_close_on_or_before_start():
    # Start date Fri 2026-12-11 is a holiday: the base is Thu 2026-12-10's close.
    holiday = date(2026, 12, 11)
    bars = _weekday_bars(date(2026, 11, 30), [float(c) for c in range(100, 114)], skip={holiday})
    assert bars[-1]["date"] == "2026-12-18"
    thu = next(b for b in bars if b["date"] == "2026-12-10")
    r = _span(bars, span_start_date=holiday.isoformat())
    assert r == pytest.approx((bars[-1]["close"] - thu["close"]) / thu["close"] * 100)


def test_weekly_span_without_enough_history_is_none():
    # History starts after the start date: no close that old, so no shorter-window guess.
    bars = _weekday_bars(date(2026, 12, 14), [float(c) for c in range(100, 110)])
    assert _span(bars, span_start_date="2026-12-11") is None


def test_daily_brief_span_unchanged():
    bars = _weekday_bars(date(2026, 11, 30), [float(c) for c in range(100, 115)])
    r1, r5, span, _ = _compute_returns_and_abnormal({"T": bars}, ["T"])
    assert span == {}
    assert r1["T"] == pytest.approx((114 - 113) / 113 * 100)
    assert r5["T"] == pytest.approx((114 - 109) / 109 * 100)


class _Stop(Exception):
    pass


def _captured_context_kwargs(monkeypatch, **run_kwargs):
    seen = {}

    def fake_build(**kwargs):
        seen.update(kwargs)
        raise _Stop()

    monkeypatch.setattr(runner, "build_digest_context", fake_build)
    with pytest.raises(_Stop):
        runner.run_digest(user_id=1, digest_date="2026-12-18", db=None, fetcher=object(), **run_kwargs)
    return seen


def test_run_digest_weekly_anchors_span_on_start_date(monkeypatch):
    seen = _captured_context_kwargs(monkeypatch, span_type="weekly")
    assert seen["start_date"] == "2026-12-11"
    assert seen["span_start_date"] == "2026-12-11"


def test_run_digest_daily_has_no_span(monkeypatch):
    seen = _captured_context_kwargs(monkeypatch, span_type="daily")
    assert seen["span_trading_days"] is None
    assert seen["span_start_date"] is None
