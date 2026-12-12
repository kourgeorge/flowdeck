"""The saved-report routes answer from our database, never from a live Yahoo quote.

They used to check the quote first, so one delisted or mistyped ticker in a
portfolio turned the whole POST /reports/batch into a 404, and a Yahoo blip turned
it and the single-ticker routes into a 503 although the reports were ours (T-317).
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
from data_layer.vendors.quote import QuoteProviderUnavailable
from models.db_models import Execution, Report, User
from routers import data_api
from services import report_service

EMPTY = {"report_run_id": None, "report_date": None, "reports": {}, "share_url": None}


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
    for ex_id, ticker, created in (
        (1, "AAPL", datetime(2026, 12, 1, 9, 0)),
        (2, "MSFT", datetime(2026, 12, 2, 9, 0)),
    ):
        db.add(Execution(
            id=ex_id, execution_type="ticker", subject_type="ticker", subject_id=ticker,
            creator_id=1, status="completed", created_at=created,
        ))
        db.add(Report(execution_id=ex_id, report_type="market_report", content=f"{ticker} market"))
    db.commit()
    db.close()
    return factory


def _client(monkeypatch, get_quote):
    svc = report_service.ReportService()
    gateway = SimpleNamespace(
        get_quote=get_quote,
        get_latest_execution_for_ticker=svc.get_latest_execution_for_ticker,
        get_analysis_run_for_date=svc.get_analysis_run_for_date,
        get_reports_with_scores=svc.get_reports_with_scores,
        list_report_dates=svc.list_report_dates,
    )
    monkeypatch.setattr(data_api, "get_data_gateway", lambda: gateway)
    app = FastAPI()
    app.include_router(data_api.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    return TestClient(app)


def _quote_calls():
    calls = []

    def unknown(ticker):
        calls.append(ticker)
        return None

    def outage(ticker):
        calls.append(ticker)
        raise QuoteProviderUnavailable("yahoo down")

    return calls, unknown, outage


def test_batch_with_unknown_ticker_returns_the_others(sessions, monkeypatch):
    calls, unknown, _ = _quote_calls()
    r = _client(monkeypatch, unknown).post(
        "/api/data/reports/batch", json={"tickers": ["AAPL", "MSFT", "OLDCO"]}
    )
    assert r.status_code == 200, r.text
    body = r.json()["tickers"]
    assert body["AAPL"]["report_run_id"] == 1
    assert body["AAPL"]["reports"]["market_report"]["content"] == "AAPL market"
    assert body["MSFT"]["report_run_id"] == 2
    assert body["MSFT"]["reports"]["market_report"]["content"] == "MSFT market"
    assert body["OLDCO"] == EMPTY
    assert calls == []


def test_quote_outage_does_not_block_saved_reports(sessions, monkeypatch):
    calls, _, outage = _quote_calls()
    client = _client(monkeypatch, outage)

    r = client.post("/api/data/reports/batch", json={"tickers": ["AAPL", "MSFT"]})
    assert r.status_code == 200, r.text
    assert r.json()["tickers"]["AAPL"]["report_run_id"] == 1

    r = client.get("/api/data/reports/AAPL")
    assert r.status_code == 200, r.text
    assert r.json()["report_run_id"] == 1
    assert r.json()["reports"]["market_report"]["content"] == "AAPL market"

    r = client.get("/api/data/reports/AAPL", params={"date": "2026-12-01"})
    assert r.status_code == 200, r.text
    assert r.json()["report_run_id"] == 1

    r = client.get("/api/data/reports/AAPL/dates")
    assert r.status_code == 200, r.text
    assert r.json() == {"ticker": "AAPL", "dates": ["2026-12-01"]}

    assert calls == []


def test_single_ticker_without_reports_keeps_todays_answers(sessions, monkeypatch):
    calls, unknown, _ = _quote_calls()
    client = _client(monkeypatch, unknown)

    r = client.get("/api/data/reports/OLDCO")
    assert r.status_code == 200, r.text
    assert r.json() == EMPTY

    r = client.get("/api/data/reports/OLDCO/dates")
    assert r.status_code == 200, r.text
    assert r.json() == {"ticker": "OLDCO", "dates": []}

    # A ?date= with no matching run is still the documented 404.
    r = client.get("/api/data/reports/AAPL", params={"date": "2026-01-01"})
    assert r.status_code == 404
    assert r.json()["detail"] == (
        "No report found for AAPL matching '2026-01-01'. "
        "See /api/data/reports/AAPL/dates for available runs."
    )
    assert calls == []
