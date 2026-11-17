"""When only the earnings calendar fails, the brief and the events tool must say so.

T-113 flagged the summary (earnings_data_unavailable / warnings) but nothing read the
flag: with a Yahoo 429 the brief got "Deterministic event score: 8.5" and the event list,
and could tell a user nothing was scheduled the week the stock reported.
"""

from __future__ import annotations

from ai_engine.briefing_agent.agents import _format_ticker_context
from ai_engine.briefing_agent.state import DigestContext
from ai_engine.processing.event import (
    DetectedEvent,
    TickerEventSummary,
    future_events_unavailable,
)
from ai_engine.tradingagents.agents.utils.events_tools import _format_events_payload

WARNING = "Upcoming earnings dates could not be loaded, so an upcoming earnings event may be missing (HTTP 429)."


def _event() -> DetectedEvent:
    return DetectedEvent(
        event_type="volume_spike",
        domain="price_technical",
        detected_on="2026-11-13",
        strength="high",
    )


def _summary(flag: bool) -> TickerEventSummary:
    return TickerEventSummary(
        ticker="AAPL",
        events=[_event()],
        event_score=8.5,
        event_count=1,
        earnings_data_unavailable=flag,
        warnings=[WARNING] if flag else [],
    )


def _payload(flag: bool) -> dict:
    return {
        "ticker": "AAPL",
        "available": True,
        "event_score": 8.5,
        "event_count": 1,
        "dominant_events": ["volume_spike"],
        "events": [{"event_type": "volume_spike", "domain": "price_technical", "strength": "high"}],
        "earnings_data_unavailable": flag,
        "warnings": [WARNING] if flag else [],
    }


def test_brief_context_warns_when_earnings_unavailable():
    ctx = DigestContext(tickers=["AAPL"], event_summaries={"AAPL": _summary(True)})
    text = _format_ticker_context(ctx, "AAPL")
    assert "Deterministic event score: 8.5" in text
    assert "an upcoming earnings event may be missing" in text
    assert "Do not say no earnings are scheduled" in text


def test_brief_context_warns_from_future_events_marker_alone():
    ctx = DigestContext(
        tickers=["AAPL"],
        future_events={"AAPL": future_events_unavailable("AAPL", "HTTP 429")},
    )
    text = _format_ticker_context(ctx, "AAPL")
    assert "Do not say no earnings are scheduled" in text
    assert "Upcoming events unavailable: HTTP 429" in text


def test_brief_context_has_no_warning_without_flag():
    ctx = DigestContext(
        tickers=["AAPL"],
        event_summaries={"AAPL": _summary(False)},
        future_events={"AAPL": {"ticker": "AAPL", "events": [], "count": 0}},
    )
    text = _format_ticker_context(ctx, "AAPL")
    assert "Deterministic event score: 8.5" in text
    assert "earnings" not in text.lower()


def test_events_tool_warns_when_earnings_unavailable():
    text = _format_events_payload("AAPL", _payload(True))
    assert "Event score: 8.5" in text
    assert "Do not say no earnings are scheduled" in text
    assert "HTTP 429" in text


def test_events_tool_has_no_warning_without_flag():
    text = _format_events_payload("AAPL", _payload(False))
    assert "Event score: 8.5" in text
    assert "could not be loaded" not in text
