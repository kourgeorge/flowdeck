"""GET /api/tickers/{ticker}/reports/{run_id} must only serve that ticker's analysis runs.

Execution ids are one shared counter, so the route used to hand back any
execution's reports: other users' private daily_digest briefs (even to a
logged-out caller) and an MSFT run under /api/tickers/AAPL/....
"""

from __future__ import annotations

import json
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
from auth import get_current_user_optional
from database import get_db
from models.db_models import Execution, Report, User
from routers import tickers
from services import report_service

ALICE_BRIEF = "Alice's brief: your TSLA and NVDA holdings ..."

# A stored step with cost data. The UI only shows cost to admins, so the
# public ticker routes must drop `usage` for everyone else (T-135).
COSTLY_STEP = {
    "agent": "market_analyst",
    "phase": "analysis",
    "kind": "llm",
    "output_preview": "AAPL looks strong",
    "usage": {"cost_usd": 0.12, "input_tokens": 900},
}
# Raw provider errors name internal hosts; the public routes must not leak them (T-140).
INTERNAL_URL = "litellm.internal"
EXTRA_STEP = {
    "agent": "focus_selector",
    "phase": "selection",
    "kind": "llm_call",
    "status": "completed",
    "output_preview": "Picked AAPL",
    "extra": {"error": "http://litellm.internal:4000 timeout"},
}
FAILED_STEP = {
    "agent": "writer",
    "phase": "synthesis",
    "kind": "llm_call",
    "status": "failed",
    "summary": "LLM writer failed; fallback markdown used",
    "output_preview": {"error": "ConnectError: http://litellm.internal:4000/v1/chat timed out"},
}
AAPL_META = json.dumps({
    "agent_steps": [COSTLY_STEP, EXTRA_STEP, FAILED_STEP],
    "cost_usd": 0.12,
    "input_tokens": 900,
})
QUOTE = {
    "ticker": "AAPL",
    "current_price": 100.0,
    "daily_change": 1.0,
    "daily_change_percent": 1.0,
    "market_status": "REGULAR",
    "currency": "USD",
    "last_update_time": "2026-11-01T15:30:00Z",
}


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(report_service, "SessionLocal", sessions)

    db = sessions()
    alice = User(email="alice@example.com")
    bob = User(email="bob@example.com")
    db.add_all([alice, bob])
    db.flush()
    created = datetime(2026, 11, 10, 9, 30)
    rows = [
        (1, "ticker", "ticker", "AAPL", "market_report", "AAPL market view"),
        (3, "ticker", "ticker", "MSFT", "market_report", "MSFT market view"),
        (77, "daily_digest", "user", str(alice.id), "daily_digest", ALICE_BRIEF),
        # A digest that happens to carry a ticker subject must still be refused:
        # the execution type, not just the subject, decides what is public.
        (78, "daily_digest", "ticker", "AAPL", "daily_digest", ALICE_BRIEF),
    ]
    for ex_id, ex_type, subj_type, subj_id, report_type, content in rows:
        db.add(Execution(
            id=ex_id, execution_type=ex_type, subject_type=subj_type, subject_id=subj_id,
            creator_id=alice.id, status="completed", created_at=created,
        ))
        meta = AAPL_META if ex_id == 1 else None
        db.add(Report(execution_id=ex_id, report_type=report_type, content=content, metadata_json=meta))
    db.commit()
    bob_id = bob.id
    db.close()

    svc = report_service.ReportService()
    gateway = SimpleNamespace(
        get_analysis_run_for_date=svc.get_analysis_run_for_date,
        get_reports_with_scores=svc.get_reports_with_scores,
        get_quote=lambda ticker: dict(QUOTE, ticker=ticker),
        get_latest_execution_for_ticker=svc.get_latest_execution_for_ticker,
        get_reports_for_run=svc.get_reports_for_run,
        get_historical_analyses=svc.get_historical_analyses,
    )
    monkeypatch.setattr(tickers, "get_data_gateway", lambda: gateway)
    monkeypatch.setattr(tickers, "get_share_url", lambda run_id: None)
    import services.data_cache as data_cache
    monkeypatch.setattr(data_cache, "get_running_analysis_run_id_for_ticker", lambda *a: None)

    def _db():
        session = sessions()
        try:
            yield session
        finally:
            session.close()

    def _make(user=None):
        app = FastAPI()
        app.include_router(tickers.router)
        app.dependency_overrides[get_current_user_optional] = lambda: user
        app.dependency_overrides[get_db] = _db
        return TestClient(app)

    _make.bob = SimpleNamespace(id=bob_id, is_admin=False)
    _make.admin = SimpleNamespace(id=bob_id, is_admin=True)
    return _make


def _url(ticker, run_id):
    return f"{tickers.router.prefix}/{ticker}/reports/{run_id}"


@pytest.mark.parametrize("run_id", [77, 78])
def test_daily_digest_is_404_without_login(make_client, run_id):
    r = make_client(None).get(_url("AAPL", run_id))
    assert r.status_code == 404
    assert ALICE_BRIEF not in r.text


@pytest.mark.parametrize("run_id", [77, 78])
def test_daily_digest_is_404_for_other_user(make_client, run_id):
    r = make_client(make_client.bob).get(_url("AAPL", run_id))
    assert r.status_code == 404
    assert ALICE_BRIEF not in r.text


def test_other_tickers_run_is_404(make_client):
    r = make_client(None).get(_url("AAPL", 3))
    assert r.status_code == 404
    assert "MSFT" not in r.text


def test_missing_and_forbidden_ids_look_the_same(make_client):
    client = make_client(None)
    missing = client.get(_url("AAPL", 999))
    digest = client.get(_url("AAPL", 77))
    assert missing.status_code == digest.status_code == 404
    assert missing.json() == digest.json()


@pytest.mark.parametrize("ticker", ["AAPL", "aapl"])
def test_own_ticker_run_is_served(make_client, ticker):
    r = make_client(None).get(_url(ticker, 1))
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"market_report"}
    assert body["market_report"]["content"] == "AAPL market view"


def _page_steps(client):
    r = client.get(f"{tickers.router.prefix}/AAPL")
    assert r.status_code == 200, r.text
    return r, r.json()["reports_with_scores"]["market_report"]["agent_steps"]


def _run_steps(client):
    r = client.get(_url("AAPL", 1))
    assert r.status_code == 200, r.text
    return r, r.json()["market_report"]["agent_steps"]


@pytest.mark.parametrize("fetch", [_page_steps, _run_steps], ids=["page", "run"])
@pytest.mark.parametrize("who", ["anonymous", "non_admin"])
def test_step_cost_hidden_from_non_admins(make_client, fetch, who):
    user = None if who == "anonymous" else make_client.bob
    r, steps = fetch(make_client(user))
    assert "usage" not in r.text
    assert "cost_usd" not in r.text
    assert "input_tokens" not in r.text
    # The rest of the step is still there; non-admins already see it.
    assert steps[0] == {k: v for k, v in COSTLY_STEP.items() if k != "usage"}


@pytest.mark.parametrize("fetch", [_page_steps, _run_steps], ids=["page", "run"])
def test_step_cost_kept_for_admins(make_client, fetch):
    _, steps = fetch(make_client(make_client.admin))
    assert steps[0]["usage"] == {"cost_usd": 0.12, "input_tokens": 900}
    assert steps[0]["agent"] == "market_analyst"


def test_truthy_but_not_true_admin_flag_gets_no_cost(make_client):
    # Only a real True counts; a stray truthy value (e.g. a string) must not unlock cost.
    _, steps = _run_steps(make_client(SimpleNamespace(id=1, is_admin="yes")))
    assert "usage" not in steps[0]


@pytest.mark.parametrize("fetch", [_page_steps, _run_steps], ids=["page", "run"])
@pytest.mark.parametrize("who", ["anonymous", "non_admin"])
def test_raw_provider_errors_hidden_from_non_admins(make_client, fetch, who):
    user = None if who == "anonymous" else make_client.bob
    r, steps = fetch(make_client(user))
    assert INTERNAL_URL not in r.text
    assert all("extra" not in step for step in steps)
    # The failed step stays visible, just without the raw error text.
    failed = steps[2]
    assert failed["status"] == "failed"
    assert failed["summary"] == FAILED_STEP["summary"]
    assert failed["output_preview"] == "This step failed."
    # A completed step keeps its real output.
    assert steps[1]["output_preview"] == "Picked AAPL"


@pytest.mark.parametrize("fetch", [_page_steps, _run_steps], ids=["page", "run"])
def test_raw_provider_errors_kept_for_admins(make_client, fetch):
    _, steps = fetch(make_client(make_client.admin))
    assert steps[1]["extra"] == EXTRA_STEP["extra"]
    assert steps[2]["output_preview"] == FAILED_STEP["output_preview"]


@pytest.mark.parametrize("who", ["anonymous", "non_admin"])
def test_ticker_page_500_hides_exception_text(make_client, monkeypatch, who):
    def _boom(*a, **k):
        raise RuntimeError("could not reach http://litellm.internal:4000 (secret-db-host)")

    monkeypatch.setattr(tickers, "_get_ticker_page_sync", _boom)
    user = None if who == "anonymous" else make_client.bob
    r = make_client(user).get(f"{tickers.router.prefix}/AAPL")
    assert r.status_code == 500
    assert INTERNAL_URL not in r.text
    assert "secret-db-host" not in r.text
    assert r.json() == {"detail": "Failed to load ticker page"}
