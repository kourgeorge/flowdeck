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
# self_contained_analyst stores str(e) of a failed tool call as the step's
# observation_preview (status "error"), and a "completed" tool_result step can
# still hold the tool's "Error: ... Underlying error: ..." text (T-141).
ERROR_HOST = "info-service.internal"
ERROR_STEP = {
    "agent": "news_analyst",
    "phase": "analysis",
    "kind": "tool_error",
    "status": "Error",
    "tool_name": "get_news",
    "observation_preview": (
        "HTTPConnectionPool(host='info-service.internal', port=8000): Max retries exceeded"
    ),
    "output_preview": "HTTPConnectionPool(host='info-service.internal', port=8000)",
    "tool_args": {"ticker": "AAPL", "api_base": "http://info-service.internal:8000"},
}
TOOL_RESULT_STEP = {
    "agent": "fundamentals_analyst",
    "phase": "analysis",
    "kind": "tool_result",
    "status": "completed",
    "tool_name": "get_fundamentals",
    "output_preview": "Fundamentals fetched",
    "observation_preview": "Error: request failed. Underlying error: http://litellm.internal:4000/v1 refused",
    "message_preview": "SYSTEM: you are the analyst for alice@example.com ...",
    "tool_calls": [{"name": "get_fundamentals", "args": {"ticker": "AAPL"}}],
    "tool_args": {"ticker": "AAPL"},
}
RESOURCE_HOST = "info-internal"
FAILED_RESOURCE = {
    "type": "global_news",
    "title": "Global news",
    "url": "https://www.reuters.com/markets/",
    "tool_name": "get_global_news",
    "tool_input": {"curr_date": "2026-11-10", "look_back_days": 7, "api_key": "sk-secret-123"},
    "tool_output": "Error: 500 Server Error for url: http://info-internal:9000/global_news",
    "tool_output_preview": "Error: 500 Server Error for url: http://info-internal:9000/global_news",
}
INTERNAL_LINK_RESOURCE = {
    "type": "global_news",
    "title": "Bad link",
    "url": "http://info-internal:9000/global_news?curr_date=2026-11-10",
}
AAPL_META = json.dumps({
    "agent_steps": [COSTLY_STEP, EXTRA_STEP, FAILED_STEP, ERROR_STEP, TOOL_RESULT_STEP],
    "resources": [FAILED_RESOURCE, INTERNAL_LINK_RESOURCE],
    "cost_usd": 0.12,
    "input_tokens": 900,
})
# A stored valuation report. Both routes used to drop every valuation field, so
# the bridge/sensitivity panels were empty after a reload or on a past run (T-146).
VALUATION_BRIDGE = {"steps": [{"label": "Enterprise value", "value": 3000.0}, {"label": "Net debt", "value": -100.0}]}
VALUATION_SENSITIVITY = {"wacc": [0.08, 0.09], "growth": [0.02, 0.03], "values": [[110.0, 120.0], [100.0, 108.0]]}
VALUATION_META = json.dumps({
    "fair_value_base": 123.45,
    "valuation_bridge": VALUATION_BRIDGE,
    "valuation_sensitivity": VALUATION_SENSITIVITY,
    "cost_usd": 0.34,
    "input_tokens": 1200,
    "total_tokens": 1500,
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
    db.add(Report(execution_id=1, report_type="valuation_report", content="AAPL valuation", metadata_json=VALUATION_META))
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
    assert set(body) == {"market_report", "valuation_report"}
    assert body["market_report"]["content"] == "AAPL market view"


def _by_agent(steps, agent):
    matches = [s for s in steps if s.get("agent") == agent]
    assert len(matches) == 1, steps
    return matches[0]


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
    assert _by_agent(steps, "market_analyst") == {k: v for k, v in COSTLY_STEP.items() if k != "usage"}


@pytest.mark.parametrize("fetch", [_page_steps, _run_steps], ids=["page", "run"])
def test_step_cost_kept_for_admins(make_client, fetch):
    _, steps = fetch(make_client(make_client.admin))
    assert _by_agent(steps, "market_analyst")["usage"] == {"cost_usd": 0.12, "input_tokens": 900}


def test_truthy_but_not_true_admin_flag_gets_no_cost(make_client):
    # Only a real True counts; a stray truthy value (e.g. a string) must not unlock cost.
    _, steps = _run_steps(make_client(SimpleNamespace(id=1, is_admin="yes")))
    assert "usage" not in _by_agent(steps, "market_analyst")


@pytest.mark.parametrize("fetch", [_page_steps, _run_steps], ids=["page", "run"])
@pytest.mark.parametrize("who", ["anonymous", "non_admin"])
def test_raw_provider_errors_hidden_from_non_admins(make_client, fetch, who):
    user = None if who == "anonymous" else make_client.bob
    r, steps = fetch(make_client(user))
    assert INTERNAL_URL not in r.text
    assert all("extra" not in step for step in steps)
    # The failed step stays visible, just without the raw error text.
    failed = _by_agent(steps, "writer")
    assert failed["status"] == "failed"
    assert failed["summary"] == FAILED_STEP["summary"]
    assert failed["output_preview"] == "This step failed."
    # A completed step keeps its real output.
    assert _by_agent(steps, "focus_selector")["output_preview"] == "Picked AAPL"


@pytest.mark.parametrize("fetch", [_page_steps, _run_steps], ids=["page", "run"])
def test_raw_provider_errors_kept_for_admins(make_client, fetch):
    _, steps = fetch(make_client(make_client.admin))
    assert _by_agent(steps, "focus_selector")["extra"] == EXTRA_STEP["extra"]
    assert _by_agent(steps, "writer")["output_preview"] == FAILED_STEP["output_preview"]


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


def _page_report(client):
    r = client.get(f"{tickers.router.prefix}/AAPL")
    assert r.status_code == 200, r.text
    return r, r.json()["reports_with_scores"]["market_report"]


def _run_report(client):
    r = client.get(_url("AAPL", 1))
    assert r.status_code == 200, r.text
    return r, r.json()["market_report"]


@pytest.mark.parametrize("fetch", [_page_report, _run_report], ids=["page", "run"])
@pytest.mark.parametrize("who", ["anonymous", "non_admin", "truthy_flag"])
def test_steps_and_resources_use_allowlist_for_non_admins(make_client, fetch, who):
    user = {
        "anonymous": None,
        "non_admin": make_client.bob,
        "truthy_flag": SimpleNamespace(id=1, is_admin="yes"),
    }[who]
    r, report = fetch(make_client(user))
    for leaked in (ERROR_HOST, INTERNAL_URL, RESOURCE_HOST, "sk-secret-123", "alice@example.com"):
        assert leaked not in r.text
    steps = report["agent_steps"]
    for step in steps:
        for private in ("message_preview", "tool_args", "tool_calls", "observation_preview", "extra", "usage"):
            assert private not in step
    # "Error" (any case) counts as failed, like "failed".
    error = _by_agent(steps, "news_analyst")
    assert error["output_preview"] == "This step failed."
    assert error["tool_name"] == "get_news"
    tool_result = _by_agent(steps, "fundamentals_analyst")
    assert tool_result["phase"] == "analysis"
    assert tool_result["output_preview"] == "Fundamentals fetched"

    resources = report["resources"]
    assert resources[0] == {
        "type": "global_news",
        "title": "Global news",
        "url": "https://www.reuters.com/markets/",
        "tool_name": "get_global_news",
        "tool_input": {"curr_date": "2026-11-10"},
    }
    # An internal link is dropped, the resource itself stays.
    assert resources[1] == {"type": "global_news", "title": "Bad link"}


@pytest.mark.parametrize("fetch", [_page_report, _run_report], ids=["page", "run"])
def test_admin_keeps_full_steps_and_resources(make_client, fetch):
    _, report = fetch(make_client(make_client.admin))
    steps = report["agent_steps"]
    assert _by_agent(steps, "news_analyst") == ERROR_STEP
    assert _by_agent(steps, "fundamentals_analyst") == TOOL_RESULT_STEP
    assert report["resources"] == [FAILED_RESOURCE, INTERNAL_LINK_RESOURCE]


@pytest.mark.parametrize(
    "path, target, message",
    [
        ("/widgets", "_get_ticker_widgets_sync", "Failed to load widget data"),
        ("/event-summaries?tickers=AAPL", "_get_ticker_event_summaries_sync", "Failed to load event summaries"),
        ("/events-batch?tickers=AAPL", "_get_ticker_event_details_sync", "Failed to load event details"),
    ],
)
def test_list_routes_500_hide_exception_text(make_client, monkeypatch, path, target, message):
    def _boom(*a, **k):
        raise RuntimeError("could not reach http://litellm.internal:4000 (secret-db-host)")

    monkeypatch.setattr(tickers, target, _boom)
    r = make_client(None).get(f"{tickers.router.prefix}{path}")
    assert r.status_code == 500
    assert INTERNAL_URL not in r.text
    assert "secret-db-host" not in r.text
    assert r.json() == {"detail": message}


def _page_reports(client):
    r = client.get(f"{tickers.router.prefix}/AAPL")
    assert r.status_code == 200, r.text
    return r, r.json()["reports_with_scores"]


def _run_reports(client):
    r = client.get(_url("AAPL", 1))
    assert r.status_code == 200, r.text
    return r, r.json()


@pytest.mark.parametrize("fetch", [_page_reports, _run_reports], ids=["page", "run"])
@pytest.mark.parametrize("who", ["anonymous", "non_admin", "admin"])
def test_valuation_fields_come_back(make_client, fetch, who):
    user = {"anonymous": None, "non_admin": make_client.bob, "admin": make_client.admin}[who]
    _, reports = fetch(make_client(user))
    valuation = reports["valuation_report"]
    assert valuation["content"] == "AAPL valuation"
    assert valuation["fair_value_base"] == 123.45
    assert valuation["valuation_bridge"] == VALUATION_BRIDGE
    assert valuation["valuation_sensitivity"] == VALUATION_SENSITIVITY
    assert valuation["key_takeaways"] == []


@pytest.mark.parametrize("fetch", [_page_reports, _run_reports], ids=["page", "run"])
@pytest.mark.parametrize("who", ["anonymous", "non_admin", "admin"])
def test_report_level_cost_never_returned(make_client, fetch, who):
    # report_service returns cost_usd and token counts on every report; ReportData
    # has no such fields, and the helper copies only listed fields, so not even
    # admins get them at report level (admins see cost on the steps).
    user = {"anonymous": None, "non_admin": make_client.bob, "admin": make_client.admin}[who]
    _, reports = fetch(make_client(user))
    for report in reports.values():
        for private in ("cost_usd", "input_tokens", "output_tokens", "total_tokens"):
            assert private not in report
