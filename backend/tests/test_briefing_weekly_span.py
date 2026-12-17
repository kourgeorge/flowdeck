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
    _, _, span, _ = _compute_returns_and_abnormal({"T": bars}, ["T"], **kwargs)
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
    # Same news window the old span_trading_days=7 gave: 7 + 2 days.
    assert seen["news_lookback_days"] == 9
    assert "span_trading_days" not in seen


def test_run_digest_daily_has_no_span(monkeypatch):
    seen = _captured_context_kwargs(monkeypatch, span_type="daily")
    assert seen["span_start_date"] is None
    assert seen["news_lookback_days"] == 2
    assert "span_trading_days" not in seen


@pytest.mark.parametrize("lookback, expected", [(None, 2), (2, 2), (9, 9)])
def test_build_digest_context_uses_given_news_lookback(monkeypatch, lookback, expected):
    # T-549: the span's news window is passed in, not derived from a bar count.
    from ai_engine.briefing_agent import context_builder

    seen = {}

    def fake_market(fetcher, digest_date, lookback_days):
        seen["market"] = lookback_days
        raise _Stop()

    monkeypatch.setattr(context_builder, "_fetch_market_context", fake_market)
    extra = {} if lookback is None else {"news_lookback_days": lookback}
    with pytest.raises(_Stop):
        context_builder.build_digest_context(
            user_id=1,
            digest_date="2026-12-18",
            max_priority_tickers=3,
            db=None,
            fetcher=object(),
            portfolio_tickers_loader=lambda uid, db: ["T"],
            **extra,
        )
    assert seen["market"] == expected


def test_span_type_is_daily_or_weekly_only():
    from typing import get_args

    from ai_engine.briefing_agent.state import SpanType

    assert set(get_args(SpanType)) == {"daily", "weekly"}


# --- T-548: moves are measured up to the brief's date, not up to the newest bar ---


def _history_past_brief_date():
    # Weekdays from Mon 2026-10-05 to Thu 2026-12-17, closes 100, 101, ... 153
    bars = _weekday_bars(date(2026, 10, 5), [float(c) for c in range(100, 154)])
    assert bars[-1]["date"] == "2026-12-17"
    return bars


def _close(bars, day):
    return next(b["close"] for b in bars if b["date"] == day)


def _last_on_or_before(bars, day):
    return [b for b in bars if b["date"] <= day][-1]


def test_past_weekly_brief_measures_up_to_brief_date():
    bars = _history_past_brief_date()
    r1, r5, span, _ = _compute_returns_and_abnormal(
        {"T": bars}, ["T"], span_start_date="2026-10-25", end_date="2026-11-01"
    )
    # 2026-11-01 is a Sunday: the end close is Fri 2026-10-30, the start close Fri 2026-10-23.
    end = _last_on_or_before(bars, "2026-11-01")
    start = _last_on_or_before(bars, "2026-10-25")
    assert end["date"] == "2026-10-30" and start["date"] == "2026-10-23"
    assert span["T"] == pytest.approx((end["close"] - start["close"]) / start["close"] * 100)
    # 1-day move: the last bar on or before the brief date against the bar before it.
    prev = _close(bars, "2026-10-29")
    assert r1["T"] == pytest.approx((end["close"] - prev) / prev * 100)
    c5 = _close(bars, "2026-10-23")
    assert r5["T"] == pytest.approx((end["close"] - c5) / c5 * 100)


def test_past_daily_brief_one_day_move_is_for_brief_date():
    bars = _history_past_brief_date()
    r1, _, _, _ = _compute_returns_and_abnormal({"T": bars}, ["T"], end_date="2026-11-04")
    c_now, c_prev = _close(bars, "2026-11-04"), _close(bars, "2026-11-03")
    assert r1["T"] == pytest.approx((c_now - c_prev) / c_prev * 100)


def test_future_brief_date_gives_no_moves():
    bars = _history_past_brief_date()
    r1, r5, span, abnormal = _compute_returns_and_abnormal(
        {"T": bars}, ["T"], span_start_date="2027-01-08", end_date="2027-01-15"
    )
    assert r1["T"] is None and r5["T"] is None and span["T"] is None
    assert abnormal["T"] is False


def test_span_start_and_end_on_same_bar_is_none_not_zero():
    bars = _history_past_brief_date()
    # Start Sat 2026-10-24 and end Sun 2026-10-25 both land on Fri 2026-10-23.
    _, _, span, _ = _compute_returns_and_abnormal(
        {"T": bars}, ["T"], span_start_date="2026-10-24", end_date="2026-10-25"
    )
    assert span["T"] is None


def test_brief_for_today_is_unchanged():
    bars = _history_past_brief_date()
    kwargs = dict(span_start_date="2026-12-10")
    before = _compute_returns_and_abnormal({"T": bars}, ["T"], **kwargs)
    after = _compute_returns_and_abnormal({"T": bars}, ["T"], end_date="2026-12-17", **kwargs)
    assert after == before
    assert after[0]["T"] == pytest.approx((153 - 152) / 152 * 100)


def test_build_digest_context_measures_up_to_digest_date(monkeypatch):
    from ai_engine.briefing_agent import context_builder

    seen = {}

    def fake_compute(history, tickers, **kwargs):
        seen.update(kwargs)
        raise _Stop()

    class _Fetcher:
        def get_quotes_batch(self, tickers):
            return {}

    monkeypatch.setattr(context_builder, "_fetch_market_context", lambda *a, **k: ({}, None, None))
    monkeypatch.setattr(context_builder, "_get_user_context_snapshot", lambda *a, **k: {})
    monkeypatch.setattr(context_builder, "_load_ohlcv_history", lambda *a, **k: {})
    monkeypatch.setattr(context_builder, "_compute_returns_and_abnormal", fake_compute)
    with pytest.raises(_Stop):
        context_builder.build_digest_context(
            user_id=1,
            digest_date="2026-11-01",
            max_priority_tickers=3,
            db=None,
            fetcher=_Fetcher(),
            portfolio_tickers_loader=lambda uid, db: ["T"],
        )
    assert seen["end_date"] == "2026-11-01"


def test_snapshot_price_for_past_brief_is_end_date_close():
    bars = _history_past_brief_date()
    live = {"current_price": 999.0}
    assert runner._snapshot_price(live, bars, "2026-11-01") == _close(bars, "2026-10-30")
    # Today: the live quote, as before.
    assert runner._snapshot_price(live, bars, "2026-12-17") == 999.0
    # Future date: no price rather than today's.
    assert runner._snapshot_price(live, bars, "2027-01-15") is None
    # No history to judge by: the live quote, as before.
    assert runner._snapshot_price(live, [], "2026-12-17") == 999.0
