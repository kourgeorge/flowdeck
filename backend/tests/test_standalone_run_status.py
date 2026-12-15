"""The standalone runner must move its Execution off "running".

Since T-297 a stock's latest report is its latest *completed* run, so a manual standalone
run left on "running" never showed up as the latest report.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import data_layer
import database
import processing
import run_analysis_standalone as standalone
from utils.dates import today_utc_iso
from services import token_service


_FULL_RUN = [
    {"market_report": "Market view"},
    {"investment_plan": "Plan", "recommendation": "BUY", "recommendation_score": 4},
    {"trader_investment_plan": "Trader plan", "trader_recommendation": "BUY"},
]


def _run(monkeypatch, tmp_path, chunks):
    events = []

    def stream(state, **kw):
        for chunk in chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    class FakeGraph:
        def __init__(self, *, config, **kwargs):
            self.propagator = SimpleNamespace(
                create_initial_state=lambda ticker, date: {"ticker": ticker},
                get_graph_args=lambda **kw: {},
            )
            self.graph = SimpleNamespace(stream=stream)

    class FakeSession:
        def close(self):
            pass

    monkeypatch.setattr(sys, "argv", [
        "run_analysis_standalone.py", "--ticker", "xyz", "--analysis-date", today_utc_iso(),
        "--info-service-url", "http://127.0.0.1:1", "--analysts", "market",
        "--results-dir", str(tmp_path),
    ])
    monkeypatch.setattr(standalone, "init_db", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", FakeSession)
    monkeypatch.setattr(token_service, "get_system_user_id", lambda db: 1)
    monkeypatch.setattr(token_service, "record_analysis_run", lambda uid, ticker, db: 77)
    monkeypatch.setattr(standalone, "get_config_from_env", lambda overrides: {})
    monkeypatch.setattr(standalone, "TradingAgentsGraph", FakeGraph)
    monkeypatch.setattr(standalone, "save_report", lambda run_id, key, content, metadata: None)
    monkeypatch.setattr(
        standalone, "update_execution_status",
        lambda run_id, status, error_message=None: events.append(("status", run_id, status, error_message)),
    )
    monkeypatch.setattr(standalone, "notify_subscribers_new_report", lambda **kw: events.append(("notify",)))
    monkeypatch.setattr(data_layer, "get_data_gateway", lambda: SimpleNamespace(get_quote=lambda t: {}))
    monkeypatch.setattr(processing, "get_ticker_event_summary", lambda gw, t, as_of_date=None: SimpleNamespace(event_score=None, dominant_events=None))
    return events


def test_full_run_marked_completed_before_notify(monkeypatch, tmp_path):
    events = _run(monkeypatch, tmp_path, _FULL_RUN)
    standalone.main()

    assert events == [("status", 77, "completed", None), ("notify",)]


def test_missing_reports_marks_failed_without_email(monkeypatch, tmp_path):
    # --analysts market but no market_report: not a complete report.
    events = _run(monkeypatch, tmp_path, _FULL_RUN[1:])
    with pytest.raises(RuntimeError):
        standalone.main()

    assert ("notify",) not in events
    assert len(events) == 1
    _, run_id, status, error = events[0]
    assert (run_id, status) == (77, "failed")
    assert "market_report" in error


def test_exception_marks_failed_and_reraises(monkeypatch, tmp_path):
    events = _run(monkeypatch, tmp_path, [{"market_report": "Market view"}, ValueError("graph blew up")])
    with pytest.raises(ValueError, match="graph blew up"):
        standalone.main()

    assert events == [("status", 77, "failed", "graph blew up")]
