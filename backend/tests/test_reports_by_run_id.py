"""Opening a ticker run by its id must not show unfinished runs to non-admins.

GET /api/tickers/{ticker}/reports/{run_id} (open to logged-out callers) and
GET /api/data/reports/{ticker}?date=<run id> matched a run of any status, so
anyone could step through run ids and read failed, cancelled or still-running
runs: half-written sections, no final decision, maybe already refunded.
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
from auth import get_current_user, get_current_user_optional
from models.db_models import Execution, Report, User
from routers import data_api, tickers
from services import report_service

ADMIN = SimpleNamespace(id=1, is_admin=True)
MEMBER = SimpleNamespace(id=1, is_admin=False)
LOGGED_OUT = None
RUNS = {"completed": 11, "failed": 12, "running": 13, "cancelled": 14}


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False}
    )
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(report_service, "SessionLocal", factory)
    db = factory()
    db.add(User(id=1, email="u@example.com"))
    for status, ex_id in RUNS.items():
        db.add(Execution(
            id=ex_id, execution_type="ticker", subject_type="ticker", subject_id="AAPL",
            creator_id=1, status=status, created_at=datetime(2026, 12, 10, 9, 0),
        ))
        db.add(Report(execution_id=ex_id, report_type="market_report", content=f"partial market {status}"))
    db.commit()
    db.close()

    svc = report_service.ReportService()
    gw = SimpleNamespace(
        get_analysis_run_for_date=svc.get_analysis_run_for_date,
        get_latest_execution_for_ticker=svc.get_latest_execution_for_ticker,
        get_reports_with_scores=svc.get_reports_with_scores,
    )
    monkeypatch.setattr(tickers, "get_data_gateway", lambda: gw)
    monkeypatch.setattr(data_api, "get_data_gateway", lambda: gw)
    monkeypatch.setattr(data_api, "get_share_url", lambda run_id: f"https://flowdeck.test/r/tok{run_id}")
    return gw


def _tickers_get(user, run_id):
    app = FastAPI()
    app.include_router(tickers.router)
    app.dependency_overrides[get_current_user_optional] = lambda: user
    return TestClient(app).get(f"{tickers.router.prefix}/AAPL/reports/{run_id}")


def _data_get(user, run_id):
    app = FastAPI()
    app.include_router(data_api.router)
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app).get("/api/data/reports/AAPL", params={"date": str(run_id)})


@pytest.mark.parametrize("status", ["failed", "running", "cancelled"])
@pytest.mark.parametrize("user", [LOGGED_OUT, MEMBER], ids=["logged_out", "member"])
def test_tickers_route_hides_unfinished_run(gateway, user, status):
    r = _tickers_get(user, RUNS[status])
    assert r.status_code == 404
    assert "partial market" not in r.text


@pytest.mark.parametrize("status", ["failed", "running", "cancelled"])
def test_data_route_hides_unfinished_run_from_member(gateway, status):
    r = _data_get(MEMBER, RUNS[status])
    assert r.status_code == 404
    assert "partial market" not in r.text


@pytest.mark.parametrize("status", ["failed", "running"])
def test_data_route_refuses_logged_out_caller(gateway, status):
    # This route needs a login, so a logged-out caller is stopped before the lookup.
    r = _data_get(LOGGED_OUT, RUNS[status])
    assert r.status_code in (401, 403)
    assert "partial market" not in r.text


@pytest.mark.parametrize("status", ["failed", "running"])
def test_admin_still_opens_unfinished_run_without_share_url(gateway, status):
    r = _tickers_get(ADMIN, RUNS[status])
    assert r.status_code == 200
    assert r.json()["market_report"]["content"] == f"partial market {status}"

    r = _data_get(ADMIN, RUNS[status])
    assert r.status_code == 200
    body = r.json()
    assert body["report_run_id"] == RUNS[status]
    assert body["share_url"] is None


@pytest.mark.parametrize("user", [LOGGED_OUT, MEMBER, ADMIN], ids=["logged_out", "member", "admin"])
def test_completed_run_opens_for_everyone(gateway, user):
    r = _tickers_get(user, RUNS["completed"])
    assert r.status_code == 200
    assert r.json()["market_report"]["content"] == "partial market completed"

    if user is not None:
        r = _data_get(user, RUNS["completed"])
        assert r.status_code == 200
        body = r.json()
        assert body["report_run_id"] == RUNS["completed"]
        assert body["share_url"] == f"https://flowdeck.test/r/tok{RUNS['completed']}"


def test_unfinished_run_id_under_other_ticker_is_still_not_found(gateway):
    # include_unfinished must not loosen the ticker check.
    assert gateway.get_analysis_run_for_date("MSFT", str(RUNS["failed"]), include_unfinished=True) is None
