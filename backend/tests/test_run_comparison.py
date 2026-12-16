"""What changed since the last run: call and score diff, ticker page and report email (T-324)."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
from models.db_models import Base, Execution, Report
from routers import tickers
from services import data_cache, email_service, report_service
from services.report_service import ReportService, diff_run_reports


def _reports(call=None, **scores):
    out = {name: {"score": score} for name, score in scores.items()}
    if call:
        out.setdefault("investment_plan", {})["recommendation"] = call
    return out


def test_call_flip_and_one_score_change():
    diff = diff_run_reports(
        _reports("BUY", fundamentals_report=4, market_report=3, investment_plan=4),
        _reports("HOLD", fundamentals_report=3, market_report=3, investment_plan=4),
        previous_run_id=7,
        previous_date="2026-11-28",
    )
    assert diff["previous_call"] == "HOLD"
    assert diff["current_call"] == "BUY"
    assert diff["call_changed"] is True
    assert diff["previous_date"] == "2026-11-28"
    assert diff["score_changes"] == [
        {"report_type": "fundamentals_report", "name": "Fundamentals", "previous": 3.0, "current": 4.0}
    ]
    assert diff["new_reports"] == [] and diff["dropped_reports"] == []


def test_missing_score_gives_no_arrow():
    diff = diff_run_reports(
        _reports("HOLD", fundamentals_report=None, market_report=2),
        _reports("HOLD", fundamentals_report=3, market_report=None),
    )
    assert diff["score_changes"] == []
    assert diff["call_changed"] is False


def test_section_in_one_run_is_new_or_dropped_not_from_zero():
    diff = diff_run_reports(
        _reports("HOLD", sentiment_report=4),
        _reports("HOLD", news_report=2),
    )
    assert diff["score_changes"] == []
    assert [r["report_type"] for r in diff["new_reports"]] == ["sentiment_report"]
    assert [r["report_type"] for r in diff["dropped_reports"]] == ["news_report"]


def test_first_run_has_nothing_to_compare():
    assert diff_run_reports(_reports("BUY", market_report=4), {}) is None
    assert diff_run_reports(_reports("BUY", market_report=4), None) is None
    assert ReportService().compare_runs(1, None) is None


def test_run_without_call_is_neither_changed_nor_unchanged():
    # A run saved after the Research Manager's structured answer failed has no call.
    diff = diff_run_reports(_reports(None, market_report=3), _reports("HOLD", market_report=3))
    assert diff["current_call"] is None and diff["previous_call"] == "HOLD"
    assert diff["call_changed"] is False
    assert diff["call_unchanged"] is False


def test_same_call_is_unchanged_and_flip_is_changed():
    same = diff_run_reports(_reports("HOLD", market_report=3), _reports("HOLD", market_report=3))
    assert same["call_unchanged"] is True and same["call_changed"] is False
    flip = diff_run_reports(_reports("BUY", market_report=3), _reports("HOLD", market_report=3))
    assert flip["call_changed"] is True and flip["call_unchanged"] is False


def test_email_for_run_without_call_says_no_call():
    changes = diff_run_reports(
        _reports(None, fundamentals_report=4), _reports("HOLD", fundamentals_report=3),
        previous_date="2026-11-28",
    )
    _subject, text, html = email_service._build_report_email_bodies("AAPL", changes=changes)
    assert "Call: none in this report (was HOLD on 2026-11-28)" in text
    assert "same as" not in text
    assert "none in this report" in html


# --- previous run lookup against a real (temporary) database ---------------

@pytest.fixture
def db(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(report_service, "SessionLocal", sessions)
    return sessions


def _add_run(sessions, run_id, created_at, call, status="completed", ticker="AAPL", **scores):
    s = sessions()
    s.add(Execution(
        id=run_id, execution_type="ticker", subject_type="ticker", subject_id=ticker,
        creator_id=1, status=status, created_at=created_at,
    ))
    for report_type, meta in _reports(call, **scores).items():
        s.add(Report(execution_id=run_id, report_type=report_type, metadata_json=json.dumps(meta)))
    s.commit()
    s.close()


def test_previous_run_is_newest_completed_before_current_even_same_day(db):
    # Same-day runs: the later morning run (id 12) is the one before the
    # afternoon run, not the earlier one, whatever order the rows come back in.
    _add_run(db, 11, datetime(2026, 12, 10, 8, 0), "SELL", market_report=1)
    _add_run(db, 12, datetime(2026, 12, 10, 9, 0), "HOLD", market_report=3)
    _add_run(db, 13, datetime(2026, 12, 10, 12, 0), "BUY", status="failed", market_report=5)
    _add_run(db, 14, datetime(2026, 12, 10, 15, 0), "BUY", market_report=4)
    _add_run(db, 20, datetime(2026, 12, 9), "HOLD", ticker="MSFT", market_report=2)

    svc = ReportService()
    assert svc.get_previous_completed_run(14) == (12, "2026-12-10")
    assert svc.get_previous_completed_run(11) is None
    diff = svc.compare_with_previous_run(14)
    assert diff["previous_run_id"] == 12
    assert diff["previous_call"] == "HOLD" and diff["current_call"] == "BUY"
    assert diff["score_changes"][0]["previous"] == 3.0
    assert diff["score_changes"][0]["current"] == 4.0
    assert [h["analysis_run_id"] for h in svc.get_historical_analyses("AAPL")] == [14, 12, 11]


def test_same_timestamp_orders_by_id(db):
    t = datetime(2026, 12, 10, 9, 0)
    _add_run(db, 31, t, "HOLD", market_report=3)
    _add_run(db, 32, t, "BUY", market_report=3)
    assert ReportService().get_previous_completed_run(32) == (31, "2026-12-10")
    assert ReportService().get_previous_completed_run(31) is None


# --- email ----------------------------------------------------------------

def test_email_subject_and_text_when_call_changed():
    changes = diff_run_reports(
        _reports("BUY", fundamentals_report=4), _reports("HOLD", fundamentals_report=3),
        previous_date="2026-11-28",
    )
    subject, text, html = email_service._build_report_email_bodies(
        "aapl", recommendation="BUY", scores=_reports("BUY", fundamentals_report=4), changes=changes,
    )
    assert subject == "AAPL: call changed HOLD → BUY"
    assert "HOLD → BUY" in text
    assert "Fundamentals: 3 → 4" in text
    assert "Changes since last report" in html and "HOLD → BUY" in html


def test_email_block_without_call_change():
    changes = diff_run_reports(
        _reports("HOLD", fundamentals_report=4), _reports("HOLD", fundamentals_report=3),
        previous_date="2026-11-28",
    )
    subject, text, _html = email_service._build_report_email_bodies("AAPL", recommendation="HOLD", changes=changes)
    assert "call changed" not in subject
    assert "Changes since last report" in text
    assert "Fundamentals: 3 → 4" in text


def test_email_has_no_block_without_earlier_run():
    subject, text, html = email_service._build_report_email_bodies(
        "AAPL", recommendation="BUY", scores=_reports("BUY", fundamentals_report=4), changes=None,
    )
    assert subject == "Your AAPL report is ready — Flowdeck"
    assert "Changes since last report" not in text
    assert "Changes since last report" not in html
    assert "→" not in text


def test_notify_passes_changes_to_email(db, monkeypatch):
    _add_run(db, 1, datetime(2026, 11, 28), "HOLD", fundamentals_report=3)
    _add_run(db, 2, datetime(2026, 12, 12), "BUY", fundamentals_report=4)
    sent = {}
    monkeypatch.setattr(email_service, "get_subscriber_emails_for_ticker", lambda t: ["a@example.com"])
    monkeypatch.setattr(
        email_service, "_delivered_any",
        lambda to, subject, text, html: sent.update(subject=subject, text=text) or True,
    )
    email_service.notify_subscribers_new_report("AAPL", 2, recommendation="BUY")
    assert sent["subject"] == "AAPL: call changed HOLD → BUY"
    assert "Fundamentals: 3 → 4" in sent["text"]

    sent.clear()
    email_service.notify_subscribers_new_report("AAPL", 1, recommendation="HOLD")
    assert "Changes since last report" not in sent["text"]


# --- ticker page ----------------------------------------------------------

class FakeGateway:
    def __init__(self, history, reports):
        self.history, self.reports = history, reports

    def get_quote(self, ticker):
        return {"ticker": ticker, "current_price": 100.0, "market_status": "OPEN",
                "last_update_time": "2026-12-12T15:00:00"}

    def get_latest_execution_for_ticker(self, ticker):
        return (self.history[0]["analysis_run_id"], "2026-12-12 10:00") if self.history else None

    def get_reports_for_run(self, run_id, execution_type=None):
        return {}

    def get_reports_with_scores(self, run_id, execution_type=None):
        return self.reports.get(run_id, {})

    def get_historical_analyses(self, ticker):
        return self.history


def _page(monkeypatch, history, reports, running=None):
    monkeypatch.setattr(tickers, "get_data_gateway", lambda: FakeGateway(history, reports))
    monkeypatch.setattr(tickers, "get_share_url", lambda run_id: None)
    monkeypatch.setattr(data_cache, "get_running_analysis_run_id_for_ticker", lambda kind, t: running)
    return tickers._get_ticker_page_sync("AAPL")


def test_ticker_page_shows_changes_since_previous_run(monkeypatch):
    history = [
        {"analysis_run_id": 2, "date": "2026-12-12", "available_reports": ["investment_plan"]},
        {"analysis_run_id": 1, "date": "2026-11-28", "available_reports": ["investment_plan"]},
    ]
    reports = {2: _reports("BUY", fundamentals_report=4), 1: _reports("HOLD", fundamentals_report=3)}
    cmp = _page(monkeypatch, history, reports).run_comparison
    assert cmp.previous_call == "HOLD" and cmp.current_call == "BUY" and cmp.call_changed
    assert cmp.previous_date == "2026-11-28"
    assert [(c.name, c.previous, c.current) for c in cmp.score_changes] == [("Fundamentals", 3.0, 4.0)]


def test_ticker_page_first_run_or_generating_has_no_comparison(monkeypatch):
    history = [{"analysis_run_id": 2, "date": "2026-12-12", "available_reports": ["investment_plan"]}]
    assert _page(monkeypatch, history, {2: _reports("BUY")}).run_comparison is None
    two = history + [{"analysis_run_id": 1, "date": "2026-11-28", "available_reports": []}]
    reports = {2: _reports("BUY"), 1: _reports("HOLD")}
    assert _page(monkeypatch, two, reports, running=3).run_comparison is None
