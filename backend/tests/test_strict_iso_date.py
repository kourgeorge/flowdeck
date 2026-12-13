"""One strict YYYY-MM-DD check shared by the date-taking routes (T-367).

Global news and reddit used a length-10 + strptime check, which let "2026-01- 5" and
full-width digits through to the vendors.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import config
import routers.data_api as data_api
from data_layer import market
from data_layer.vendors import interface, reddit_utils
from routers._dates import is_strict_iso_date
from routers.data_api import router as data_router

LOOSE = "2026-01- 5"


def test_real_date_is_accepted():
    assert is_strict_iso_date("2026-12-13") is True


@pytest.mark.parametrize(
    "value",
    [LOOSE, "2026-1-5", "２０２６-１２-１３", "12/01/2026", "2026-13-45", "", None, 20261213],
)
def test_other_spellings_are_refused(value):
    assert is_strict_iso_date(value) is False


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", False)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


def test_global_news_refuses_loose_date(monkeypatch, client):
    calls = []
    monkeypatch.setitem(interface.VENDOR_METHODS, "get_global_news", {"yfinance": lambda *a, **k: calls.append(a)})
    resp = client.get("/api/data/global-news", params={"curr_date": LOOSE})
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "curr_date must be YYYY-MM-DD"}
    assert calls == []


@pytest.mark.parametrize("field", ["start_date", "end_date"])
def test_reddit_refuses_loose_date(monkeypatch, client, field):
    clients = []
    monkeypatch.setattr(reddit_utils, "get_reddit_client", lambda: clients.append(1))
    params = {"start_date": "2026-12-01", "end_date": "2026-12-12", "search_terms": "AAPL", field: LOOSE}
    resp = client.get("/api/data/reddit-company-social/AAPL", params=params)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "start_date and end_date must be YYYY-MM-DD"}
    assert clients == []


# T-371: three more user-supplied dates went through plain strptime: digest history
# slots, ?date= on reports-by-ticker, and the service behind it.


@pytest.fixture
def digest_client(monkeypatch):
    import database
    from auth import get_current_user
    from routers import digest as digest_router

    looked_up = []
    monkeypatch.setattr(
        digest_router, "svc_get_digests_for_date",
        lambda db, user_id, slot, timezone_name=None: looked_up.append(slot) or [],
    )
    app = FastAPI()
    app.include_router(digest_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, email=None)
    app.dependency_overrides[database.get_db] = lambda: None
    return TestClient(app), looked_up


@pytest.mark.parametrize("slot", ["2026-1-5", "w:2026-1-5", "w:" + LOOSE, "\uff12\uff10\uff12\uff16-12-13"])
def test_digest_history_refuses_loose_slot(digest_client, slot):
    client, looked_up = digest_client
    resp = client.get(f"/api/digest/history/{slot}")
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": "Invalid slot format, expected YYYY-MM-DD or w:YYYY-MM-DD"}
    assert looked_up == []


@pytest.mark.parametrize("slot", ["2026-01-05", "w:2026-01-05"])
def test_digest_history_accepts_strict_slot(digest_client, slot):
    client, looked_up = digest_client
    resp = client.get(f"/api/digest/history/{slot}")
    assert resp.status_code == 200, resp.text
    assert looked_up == [slot]


@pytest.fixture
def report_svc(tmp_path, monkeypatch):
    import database
    from models.db_models import Execution, User
    from services import report_service

    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(report_service, "SessionLocal", sessions)
    db = sessions()
    user = User(email="u@example.com")
    db.add(user)
    db.flush()
    db.add(Execution(
        id=1, execution_type="ticker", subject_type="ticker", subject_id="AAPL",
        creator_id=user.id, status="completed", created_at=datetime(2026, 1, 5, 10, 0),
    ))
    db.commit()
    db.close()
    return report_service.ReportService()


def test_service_returns_none_for_loose_date(report_svc):
    assert report_svc.get_analysis_run_for_date("AAPL", "2026-1-5") is None
    assert report_svc.get_analysis_run_for_date("AAPL", LOOSE) is None


def test_service_finds_run_for_strict_date(report_svc):
    assert report_svc.get_analysis_run_for_date("AAPL", "2026-01-05")[0] == 1


@pytest.fixture
def reports_client(report_svc, monkeypatch):
    from auth import get_current_user

    gateway = SimpleNamespace(
        get_quote=lambda t: {"symbol": t},
        get_analysis_run_for_date=report_svc.get_analysis_run_for_date,
        get_latest_execution_for_ticker=report_svc.get_latest_execution_for_ticker,
        get_reports_with_scores=lambda ex_id, execution_type: {"market_report": {"content": f"run {ex_id}"}},
    )
    monkeypatch.setattr(data_api, "get_data_gateway", lambda: gateway)
    app = FastAPI()
    app.include_router(data_router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    return TestClient(app)


@pytest.mark.parametrize("bad", ["2026-1-5", LOOSE])
def test_reports_by_date_refuses_loose_date(reports_client, bad):
    resp = reports_client.get("/api/data/reports/AAPL", params={"date": bad})
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"Invalid date '{bad.strip()}'. Use YYYY-MM-DD or a numeric analysis_run_id."


def test_reports_by_date_accepts_strict_date(reports_client):
    resp = reports_client.get("/api/data/reports/AAPL", params={"date": "2026-01-05"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["report_run_id"] == 1
