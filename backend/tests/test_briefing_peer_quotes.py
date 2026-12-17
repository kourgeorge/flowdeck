"""A peer with no quote must not fail the whole brief.

Production run 4194 (2026-12-15) failed with "5 validation errors for DigestContext
peer_quotes.QCOM Input should be a valid dictionary [input_value=None]":
get_quotes_batch returns None for a symbol it has no quote for, and that None was
copied straight into peer_quotes, whose values must be dicts.
"""

from __future__ import annotations

from ai_engine.briefing_agent import agents, context_builder, runner
from ai_engine.processing.event import TickerEventSummary

_AMD_QUOTE = {"symbol": "AMD", "current_price": 150.0, "change_percent": 1.2}


class _Fetcher:
    # First call is the portfolio quotes, second is the peer quotes.
    def __init__(self):
        self.calls = 0

    def get_quotes_batch(self, tickers):
        self.calls += 1
        if self.calls == 1:
            return {"NVDA": {"symbol": "NVDA", "current_price": 120.0}}
        return {"NVDA": {"symbol": "NVDA", "current_price": 120.0}, "QCOM": None, "AMD": dict(_AMD_QUOTE)}

    def get_company_info_batch(self, tickers):
        return {t: {"sector": "Technology", "industry": "Semiconductors"} for t in tickers}


def _build(monkeypatch):
    monkeypatch.setattr(context_builder, "_get_user_context_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(context_builder, "_fetch_market_context", lambda *a, **k: ({}, None, None))
    monkeypatch.setattr(context_builder, "_load_ohlcv_history", lambda *a, **k: {})
    monkeypatch.setattr(context_builder, "_load_future_events", lambda f, tickers: {})
    monkeypatch.setattr(context_builder, "_load_insider_transactions", lambda f, tickers, limit: {})
    monkeypatch.setattr(context_builder, "_load_rsi_maps", lambda *a, **k: {})
    monkeypatch.setattr(context_builder, "get_ticker_event_summary", lambda f, t, **k: TickerEventSummary(ticker=t))
    monkeypatch.setattr(context_builder, "_has_recent_news", lambda *a, **k: {})
    monkeypatch.setattr(
        context_builder,
        "_rank_tickers",
        lambda tickers, *a, **k: ({t: 1.0 for t in tickers}, list(tickers)),
    )
    monkeypatch.setattr(context_builder, "_load_ticker_evidence", lambda *a, **k: ({}, {}, {}))
    monkeypatch.setattr(context_builder, "_fetch_polymarket_markets", lambda *_: {})
    return context_builder.build_digest_context(
        user_id=1,
        digest_date="2026-12-15",
        max_priority_tickers=5,
        db=None,
        fetcher=_Fetcher(),
        portfolio_tickers_loader=lambda uid, db: ["NVDA", "QCOM", "AMD"],
    )


def test_peer_without_quote_is_dropped_and_others_kept(monkeypatch):
    ctx = _build(monkeypatch)
    assert "QCOM" not in ctx.peer_quotes
    assert ctx.peer_quotes["AMD"] == _AMD_QUOTE
    assert "QCOM" in ctx.peer_tickers["NVDA"]


def test_ticker_prompt_and_snapshot_handle_missing_peer_quote(monkeypatch):
    ctx = _build(monkeypatch)
    text = agents._format_ticker_context(ctx, "NVDA")
    assert "AMD:" in text
    assert "QCOM:" not in text

    snapshot = runner._build_ticker_resource_snapshot(ctx, "NVDA")
    peers = {row["ticker"]: row["quote"] for row in snapshot["peer_context"]}
    assert peers["QCOM"] is None
    assert peers["AMD"] == _AMD_QUOTE
