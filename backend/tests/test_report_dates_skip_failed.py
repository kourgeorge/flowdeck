"""Report dates, date lookups, history and the daily sync must skip failed runs.

GET /api/data/reports/{ticker}/dates used to 500 on every call (a
query(distinct(func.date(...))) form SQLAlchemy cannot map back to a column).
And T-297's "latest completed run" rule did not reach the date-based readers:
a completed run plus a failed retry the same day opened the failed one, a
ticker whose only run that day failed was skipped by the major-stocks sync
until the next day, and the history listed failed runs.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database
from auth import get_current_user
from models.db_models import Execution, Report, User
from routers import data_api
from services import report_service


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False}
    )
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(report_service, "SessionLocal", factory)
    db = factory()
    db.add(User(id=1, email="u@example.com"))
    db.commit()
    db.close()
    return factory


def _add_run(sessions, ex_id, status, created, ticker="MSFT", reports=None):
    db = sessions()
    db.add(Execution(
        id=ex_id, execution_type="ticker", subject_type="ticker", subject_id=ticker,
        creator_id=1, status=status, created_at=created,
    ))
    for report_type, content in (reports or {"market_report": f"run {ex_id}"}).items():
        db.add(Report(execution_id=ex_id, report_type=report_type, content=content))
    db.commit()
    db.close()


def _client(monkeypatch):
    svc = report_service.ReportService()
    gateway = SimpleNamespace(
        get_quote=lambda t: {"symbol": t},
        list_report_dates=svc.list_report_dates,
    )
    monkeypatch.setattr(data_api, "get_data_gateway", lambda: gateway)
    app = FastAPI()
    app.include_router(data_api.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    return TestClient(app)


def test_dates_route_lists_completed_dates_newest_first(sessions, monkeypatch):
    _add_run(sessions, 1, "completed", datetime(2026, 12, 1, 9, 0))
    _add_run(sessions, 2, "completed", datetime(2026, 12, 1, 15, 0))  # same day: one entry
    _add_run(sessions, 3, "failed", datetime(2026, 12, 5, 9, 0))
    _add_run(sessions, 4, "completed", datetime(2026, 12, 8, 9, 0))
    _add_run(sessions, 5, "running", datetime(2026, 12, 10, 9, 0))
    _add_run(sessions, 6, "completed", datetime(2026, 12, 9, 9, 0), ticker="AAPL")

    r = _client(monkeypatch).get("/api/data/reports/msft/dates")
    assert r.status_code == 200, r.text
    assert r.json() == {"ticker": "MSFT", "dates": ["2026-12-08", "2026-12-01"]}


def test_date_lookup_prefers_completed_run_same_day(sessions):
    _add_run(sessions, 1, "completed", datetime(2026, 12, 10, 9, 0))
    _add_run(sessions, 2, "failed", datetime(2026, 12, 10, 15, 0))
    svc = report_service.ReportService()
    assert svc.get_analysis_run_for_date("MSFT", "2026-12-10")[0] == 1


def test_date_lookup_newest_completed_wins_and_ties_break_on_id(sessions):
    same_time = datetime(2026, 12, 10, 9, 0)
    _add_run(sessions, 1, "completed", same_time)
    _add_run(sessions, 2, "completed", same_time)
    svc = report_service.ReportService()
    assert svc.get_analysis_run_for_date("MSFT", "2026-12-10")[0] == 2


def test_date_with_only_failed_run_finds_nothing(sessions):
    _add_run(sessions, 1, "failed", datetime(2026, 12, 10, 9, 0))
    assert report_service.ReportService().get_analysis_run_for_date("MSFT", "2026-12-10") is None


def test_numeric_run_id_opens_failed_run_only_when_asked(sessions):
    _add_run(sessions, 7, "failed", datetime(2026, 12, 10, 9, 0))
    svc = report_service.ReportService()
    assert svc.get_analysis_run_for_date("MSFT", "7") is None
    assert svc.get_analysis_run_for_date("MSFT", "7", include_unfinished=True)[0] == 7


def test_has_report_for_date_ignores_failed_but_counts_running(sessions):
    _add_run(sessions, 1, "failed", datetime(2026, 12, 10, 9, 0))
    _add_run(sessions, 2, "running", datetime(2026, 12, 10, 9, 0), ticker="AAPL")
    svc = report_service.ReportService()
    assert svc.has_report_for_date("MSFT", "2026-12-10") is False
    assert svc.has_report_for_date("AAPL", "2026-12-10") is True


def test_sync_retries_ticker_whose_only_run_failed(sessions, monkeypatch):
    import sync_major_stocks

    monkeypatch.setattr(sync_major_stocks, "MAJOR_TICKERS", ["MSFT", "AAPL", "NVDA"])
    _add_run(sessions, 1, "failed", datetime(2026, 12, 10, 9, 0), ticker="MSFT")
    _add_run(sessions, 2, "completed", datetime(2026, 12, 10, 9, 0), ticker="AAPL")
    _add_run(sessions, 3, "running", datetime(2026, 12, 10, 9, 0), ticker="NVDA")

    triggered, skipped = sync_major_stocks.get_missing_and_skipped("2026-12-10")
    assert triggered == ["MSFT"]
    assert skipped == ["AAPL", "NVDA"]


def test_history_lists_completed_runs_only(sessions):
    _add_run(sessions, 1, "completed", datetime(2026, 12, 1, 9, 0))
    _add_run(sessions, 2, "failed", datetime(2026, 12, 5, 9, 0))
    _add_run(sessions, 3, "cancelled", datetime(2026, 12, 6, 9, 0))
    _add_run(sessions, 4, "completed", datetime(2026, 12, 8, 9, 0))
    history = report_service.ReportService().get_historical_analyses("MSFT")
    assert [h["analysis_run_id"] for h in history] == [4, 1]


def test_tickers_for_date_lists_completed_only(sessions):
    day = datetime(2026, 12, 10, 9, 0)
    _add_run(sessions, 1, "failed", day, ticker="MSFT")
    _add_run(sessions, 2, "completed", day, ticker="AAPL")
    _add_run(sessions, 3, "running", day, ticker="NVDA")
    svc = report_service.ReportService()
    assert svc.get_tickers_with_reports_for_date("2026-12-10") == ["AAPL"]
    assert svc.get_tickers_with_reports_for_date_paginated("2026-12-10", 10, 0) == (["AAPL"], 1)


def _recently_analyzed_mix(sessions):
    # MSFT's only run failed (was an empty card); NVDA's newer run failed, so
    # it must sort by its Dec 5 completed run, not the Dec 11 failure.
    _add_run(sessions, 1, "completed", datetime(2026, 12, 1, 9, 0), ticker="AAPL")
    _add_run(sessions, 2, "failed", datetime(2026, 12, 10, 9, 0), ticker="MSFT")
    _add_run(sessions, 3, "completed", datetime(2026, 12, 5, 9, 0), ticker="NVDA")
    _add_run(sessions, 4, "failed", datetime(2026, 12, 11, 9, 0), ticker="NVDA")


def test_latest_analyzed_lists_completed_only(sessions):
    _recently_analyzed_mix(sessions)
    svc = report_service.ReportService()
    assert svc.get_latest_analyzed_tickers() == ["NVDA", "AAPL"]
    assert svc.get_latest_analyzed_tickers_paginated(10, 0) == (["NVDA", "AAPL"], 2)
    assert svc.get_latest_analyzed_tickers_paginated(1, 1) == (["AAPL"], 2)


def test_recent_days_lists_completed_only(sessions):
    _recently_analyzed_mix(sessions)
    svc = report_service.ReportService()
    assert svc.get_tickers_with_reports_for_recent_days("2026-12-11", 14) == ["NVDA", "AAPL"]
    assert svc.get_tickers_with_reports_for_recent_days_paginated("2026-12-11", 14, 10, 0) == (
        ["NVDA", "AAPL"], 2,
    )
    # Window Dec 3-11: AAPL's Dec 1 run is out, MSFT's failed run never counts.
    assert svc.get_tickers_with_reports_for_recent_days("2026-12-11", 9) == ["NVDA"]
    assert svc.get_tickers_with_reports_for_recent_days_paginated("2026-12-11", 9, 10, 0) == (
        ["NVDA"], 1,
    )
