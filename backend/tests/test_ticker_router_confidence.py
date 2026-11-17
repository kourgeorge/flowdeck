"""Confidence on the widgets list and ticker page must come from the same report
as the recommendation (T-129). Before the fix it was picked in its own report order,
so an investment_plan with no call but a confidence of 0.5 lent that 0.5 to a SELL
from final_trade_decision, and a run with no recommendation still showed a confidence.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from routers import tickers as tickers_router

QUOTE = {
    "ticker": "AAPL",
    "current_price": 100.0,
    "daily_change": 1.0,
    "daily_change_percent": 1.0,
    "market_status": "REGULAR",
    "currency": "USD",
    "last_update_time": "2026-11-01T15:30:00Z",
}

MIXED = {
    "investment_plan": {"recommendation": None, "confidence": 0.5, "score": 4},
    "final_trade_decision": {"recommendation": "SELL", "confidence": 0.9},
}

NO_CALL = {
    "investment_plan": {"recommendation": None, "confidence": 0.5, "score": 4},
    "trader_investment_plan": {"recommendation": None, "confidence": 0.7},
}


def _widget(monkeypatch, reports):
    gw = MagicMock()
    gw.get_quotes_batch.return_value = {"AAPL": QUOTE}
    gw.get_company_info_batch.return_value = {"AAPL": {"name": "Apple Inc."}}
    gw.get_latest_widget_data_for_tickers.return_value = {
        "AAPL": {"report_date": "2026-11-01", "reports_with_scores": reports}
    }
    monkeypatch.setattr(tickers_router, "get_data_gateway", lambda: gw)
    resp = tickers_router._get_ticker_widgets_sync("AAPL", None, include_events=False)
    assert len(resp.widgets) == 1
    return resp.widgets[0]


def _page(monkeypatch, reports):
    gw = MagicMock()
    gw.get_quote.return_value = QUOTE
    gw.get_latest_execution_for_ticker.return_value = (42, "2026-11-01")
    gw.get_reports_for_run.return_value = {}
    gw.get_reports_with_scores.return_value = reports
    gw.get_historical_analyses.return_value = []
    monkeypatch.setattr(tickers_router, "get_data_gateway", lambda: gw)
    monkeypatch.setattr(tickers_router, "get_share_url", lambda run_id: None)
    import services.data_cache as data_cache
    monkeypatch.setattr(data_cache, "get_running_analysis_run_id_for_ticker", lambda *a: None)
    return tickers_router._get_ticker_page_sync("AAPL")


def test_widget_confidence_comes_from_recommending_report(monkeypatch):
    widget = _widget(monkeypatch, MIXED)
    assert widget.recommendation == "SELL"
    assert widget.confidence == 0.9


def test_widget_without_recommendation_has_no_confidence(monkeypatch):
    widget = _widget(monkeypatch, NO_CALL)
    assert widget.recommendation is None
    assert widget.confidence is None


def test_page_confidence_comes_from_recommending_report(monkeypatch):
    page = _page(monkeypatch, MIXED)
    assert page.recommendation is not None
    assert page.recommendation.recommendation == "SELL"
    assert page.recommendation.confidence == 0.9
    assert page.recommendation.source == "final_trade_decision"


def test_page_without_recommendation_has_no_confidence(monkeypatch):
    page = _page(monkeypatch, NO_CALL)
    assert page.recommendation is None


def test_score_fallback_stays_inside_recommending_report(monkeypatch):
    reports = {
        "investment_plan": {"recommendation": None, "confidence": 0.5},
        "final_trade_decision": {"recommendation": "BUY", "score": 4},
    }
    assert _widget(monkeypatch, reports).confidence == 0.8
    assert _page(monkeypatch, reports).recommendation.confidence == 0.8
