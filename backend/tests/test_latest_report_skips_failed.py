"""The "latest" report must mean the latest COMPLETED run.

Failed and cancelled runs are kept for audit and keep the partial reports they
wrote before stopping. When "latest" ignored status, one failed AAPL run (only a
half-written market report) replaced the last good report on the dashboard
widgets, GET /api/data/reports/AAPL, the ticker page, chat agent and daily brief.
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


def _add_run(sessions, ex_id, status, created, reports, ticker="AAPL"):
    db = sessions()
    db.add(Execution(
        id=ex_id, execution_type="ticker", subject_type="ticker", subject_id=ticker,
        creator_id=1, status=status, created_at=created,
    ))
    for report_type, content in reports.items():
        db.add(Report(execution_id=ex_id, report_type=report_type, content=content))
    db.commit()
    db.close()


def _client(monkeypatch):
    svc = report_service.ReportService()
    gateway = SimpleNamespace(
        get_quote=lambda t: {"symbol": t},
        get_latest_execution_for_ticker=svc.get_latest_execution_for_ticker,
        get_reports_with_scores=svc.get_reports_with_scores,
    )
    monkeypatch.setattr(data_api, "get_data_gateway", lambda: gateway)
    app = FastAPI()
    app.include_router(data_api.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    return TestClient(app)


GOOD = {"market_report": "good market", "news_report": "good news"}
PARTIAL = {"market_report": "partial market"}


def test_failed_run_does_not_hide_completed(sessions, monkeypatch):
    _add_run(sessions, 1, "completed", datetime(2026, 12, 1, 9, 0), GOOD)
    _add_run(sessions, 2, "failed", datetime(2026, 12, 10, 9, 0), PARTIAL)
    svc = report_service.ReportService()

    assert svc.get_latest_execution("ticker", "ticker", "AAPL")[0] == 1
    assert svc.get_latest_execution_for_ticker("aapl")[0] == 1

    widget = svc.get_latest_widget_data_for_tickers(["AAPL"])["AAPL"]
    assert widget["execution_id"] == 1
    assert widget["reports_with_scores"]["market_report"]["content"] == "good market"
    assert "news_report" in widget["reports_with_scores"]

    r = _client(monkeypatch).get("/api/data/reports/AAPL")
    assert r.status_code == 200
    body = r.json()
    assert body["report_run_id"] == 1
    assert body["reports"]["market_report"]["content"] == "good market"


def test_cancelled_and_running_runs_are_skipped(sessions):
    _add_run(sessions, 1, "completed", datetime(2026, 12, 1, 9, 0), GOOD)
    _add_run(sessions, 2, "cancelled", datetime(2026, 12, 9, 9, 0), PARTIAL)
    _add_run(sessions, 3, "running", datetime(2026, 12, 10, 9, 0), PARTIAL)
    svc = report_service.ReportService()
    assert svc.get_latest_execution_for_ticker("AAPL")[0] == 1
    assert svc.get_latest_widget_data_for_tickers(["AAPL"])["AAPL"]["execution_id"] == 1


def test_newer_completed_run_wins(sessions, monkeypatch):
    _add_run(sessions, 1, "completed", datetime(2026, 12, 1, 9, 0), GOOD)
    _add_run(sessions, 2, "failed", datetime(2026, 12, 5, 9, 0), PARTIAL)
    _add_run(sessions, 3, "completed", datetime(2026, 12, 10, 9, 0), {"market_report": "newer"})
    svc = report_service.ReportService()
    assert svc.get_latest_execution_for_ticker("AAPL")[0] == 3
    assert svc.get_latest_widget_data_for_tickers(["AAPL"])["AAPL"]["execution_id"] == 3
    assert _client(monkeypatch).get("/api/data/reports/AAPL").json()["report_run_id"] == 3


def test_only_failed_runs_means_no_report(sessions, monkeypatch):
    _add_run(sessions, 1, "failed", datetime(2026, 12, 10, 9, 0), PARTIAL)
    _add_run(sessions, 2, "completed", datetime(2026, 12, 10, 9, 0), GOOD, ticker="MSFT")
    svc = report_service.ReportService()
    assert svc.get_latest_execution_for_ticker("AAPL") is None

    widgets = svc.get_latest_widget_data_for_tickers(["AAPL", "MSFT"])
    assert "AAPL" not in widgets
    assert widgets["MSFT"]["execution_id"] == 2

    # Same answer the route gives today for a ticker with no runs at all.
    r = _client(monkeypatch).get("/api/data/reports/AAPL")
    assert r.status_code == 200
    assert r.json() == {"report_run_id": None, "report_date": None, "reports": {}, "share_url": None}


def test_exclude_execution_id_skips_that_run(sessions):
    # A new analysis seeds itself from the run before it; it must never get itself back.
    _add_run(sessions, 1, "completed", datetime(2026, 12, 1, 9, 0), GOOD)
    _add_run(sessions, 2, "completed", datetime(2026, 12, 10, 9, 0), {"market_report": "newer"})
    svc = report_service.ReportService()
    assert svc.get_latest_execution_for_ticker("aapl", exclude_execution_id=2)[0] == 1
    assert svc.get_latest_execution("ticker", "ticker", "AAPL", exclude_execution_id=2)[0] == 1
    assert svc.get_latest_execution_for_ticker("AAPL", exclude_execution_id=1)[0] == 2
    assert svc.get_latest_execution_for_ticker("AAPL", exclude_execution_id=99)[0] == 2
