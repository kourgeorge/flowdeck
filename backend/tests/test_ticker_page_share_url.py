"""The ticker page gives no share link while an analysis is still running.

While a run is generating, the page swaps in the running run's id, and a share
link for a run that isn't completed answers 404 (T-378). So the "Copy
shareable link" button handed out dead links during a run (T-379).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from routers import tickers
from services import data_cache

COMPLETED_RUN_ID = 41
RUNNING_RUN_ID = 42


class FakeGateway:
    def get_quote(self, ticker):
        return {
            "ticker": ticker,
            "current_price": 100.0,
            "market_status": "OPEN",
            "last_update_time": "2026-12-12T15:00:00",
        }

    def get_latest_execution_for_ticker(self, ticker):
        return (COMPLETED_RUN_ID, "2026-12-12")

    def get_reports_for_run(self, run_id, execution_type=None):
        return {}

    def get_reports_with_scores(self, run_id, execution_type=None):
        return {}

    def get_historical_analyses(self, ticker):
        return []


def _setup(monkeypatch, running_run_id):
    monkeypatch.setattr(tickers, "get_data_gateway", lambda: FakeGateway())
    monkeypatch.setattr(tickers, "get_share_url", lambda run_id: f"https://app.test/r/run-{run_id}")
    monkeypatch.setattr(
        data_cache, "get_running_analysis_run_id_for_ticker", lambda kind, ticker: running_run_id
    )


def test_no_share_url_while_run_is_generating(monkeypatch):
    _setup(monkeypatch, RUNNING_RUN_ID)
    page = tickers._get_ticker_page_sync("AAPL")
    assert page.is_generating is True
    assert page.share_url is None


def test_share_url_is_completed_run_when_nothing_running(monkeypatch):
    _setup(monkeypatch, None)
    page = tickers._get_ticker_page_sync("AAPL")
    assert page.is_generating is False
    assert page.share_url == f"https://app.test/r/run-{COMPLETED_RUN_ID}"
