"""/api/data/reports/{ticker} and /reports/batch hide private report data from non-admins (T-339).

Both routes used to return the stored report dicts unchanged, so any signed-in
user got raw tool outputs (a failed call's "500 Server Error for url:
http://info-internal:9000/..."), provider errors naming internal hosts, full
prompts and cost, while the ticker routes already cut these down (T-141).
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
from auth import get_current_user, get_current_user_optional
from database import get_db
from models.db_models import Execution, Report, User
from routers import data_api, tickers
from routers._public_report import (
    PRIVATE_REPORT_FIELDS,
    PUBLIC_RESOURCE_FIELDS,
    PUBLIC_RESOURCE_TOOL_INPUT,
    PUBLIC_STEP_FIELDS,
)
from services import report_service

INTERNAL_HOSTS = ("info-internal", "litellm.internal")
FAILED_RESOURCE = {
    "type": "quote",
    "title": "Quote",
    "ticker": "AAPL",
    "url": "http://info-internal:9000/quote",
    "tool_name": "get_quote",
    "tool_input": {"ticker": "AAPL", "api_key": "sk-test-not-real"},
    "tool_output": "500 Server Error for url: http://info-internal:9000/quote",
    "tool_output_preview": "500 Server Error for url: http://info-internal:9000/quote",
}
FAILED_STEP = {
    "agent": "market_analyst",
    "phase": "analysis",
    "kind": "llm_call",
    "status": "failed",
    "summary": "Market analyst failed",
    "output_preview": "(Market summary unavailable: http://litellm.internal:4000 timeout)",
    "message_preview": "SYSTEM: you are the analyst for alice@example.com ...",
    "observation_preview": "HTTPConnectionPool(host='info-internal', port=9000)",
    "tool_args": {"ticker": "AAPL", "api_base": "http://info-internal:9000"},
    "tool_calls": [{"name": "get_quote", "args": {"ticker": "AAPL"}}],
    "extra": {"error": "ConnectError: http://litellm.internal:4000/v1/chat"},
    "usage": {"cost_usd": 0.12, "input_tokens": 900},
}
OK_STEP = {
    "agent": "trader",
    "phase": "decision",
    "kind": "llm_call",
    "status": "completed",
    "output_preview": "BUY with stops",
    "usage": {"cost_usd": 0.05},
}
TPS_PLAN = "Entry 100, stop 90, target 120."
CONTENT = "AAPL market view: strong."
META = {
    "recommendation": "BUY",
    "confidence": "high",
    "tps_plan": TPS_PLAN,
    "agent_steps": [FAILED_STEP, OK_STEP],
    "resources": [FAILED_RESOURCE],
    "cost_usd": 0.17,
    "input_tokens": 900,
    "output_tokens": 300,
    "total_tokens": 1200,
}
PRIVATE_KEYS = (
    "tool_output", "tool_output_preview", "extra", "message_preview",
    "observation_preview", "tool_args", "tool_calls", "usage",
    "cost_usd", "input_tokens", "output_tokens", "total_tokens",
)


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(report_service, "SessionLocal", sessions)

    db = sessions()
    alice = User(email="alice@example.com")
    db.add(alice)
    db.flush()
    db.add(Execution(
        id=1, execution_type="ticker", subject_type="ticker", subject_id="AAPL",
        creator_id=alice.id, status="completed", created_at=datetime(2026, 12, 1, 9, 30),
    ))
    db.add(Report(execution_id=1, report_type="market_report", content=CONTENT, metadata_json=json.dumps(META)))
    db.commit()
    db.close()

    svc = report_service.ReportService()
    gateway = SimpleNamespace(
        get_analysis_run_for_date=svc.get_analysis_run_for_date,
        get_reports_with_scores=svc.get_reports_with_scores,
        get_quote=lambda ticker: {
            "ticker": ticker, "current_price": 100.0, "daily_change": 1.0,
            "daily_change_percent": 1.0, "market_status": "REGULAR", "currency": "USD",
            "last_update_time": "2026-12-01T15:30:00Z",
        },
        get_latest_execution_for_ticker=svc.get_latest_execution_for_ticker,
        get_reports_for_run=svc.get_reports_for_run,
        get_historical_analyses=svc.get_historical_analyses,
    )
    for mod in (tickers, data_api):
        monkeypatch.setattr(mod, "get_data_gateway", lambda: gateway)
        monkeypatch.setattr(mod, "get_share_url", lambda run_id: None)
    import services.data_cache as data_cache
    monkeypatch.setattr(data_cache, "get_running_analysis_run_id_for_ticker", lambda *a: None)

    def _db():
        session = sessions()
        try:
            yield session
        finally:
            session.close()

    def _make(user):
        app = FastAPI()
        app.include_router(tickers.router)
        app.include_router(data_api.router)
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_current_user_optional] = lambda: user
        app.dependency_overrides[get_db] = _db
        return TestClient(app)

    return _make


NON_ADMINS = {
    "non_admin": SimpleNamespace(id=1, is_admin=False),
    # A truthy flag is not enough, as on the ticker routes.
    "truthy_flag": SimpleNamespace(id=1, is_admin="yes"),
}
ADMIN = SimpleNamespace(id=1, is_admin=True)


def _single(client):
    r = client.get("/api/data/reports/AAPL")
    assert r.status_code == 200, r.text
    return r.json()["reports"]["market_report"]


def _batch(client):
    r = client.post("/api/data/reports/batch", json={"tickers": ["AAPL"]})
    assert r.status_code == 200, r.text
    return r.json()["tickers"]["AAPL"]["reports"]["market_report"]


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


def _ticker_report(client):
    r = client.get(f"{tickers.router.prefix}/AAPL")
    assert r.status_code == 200, r.text
    return r.json()["reports_with_scores"]["market_report"]


@pytest.mark.parametrize("fetch", [_single, _batch], ids=["single", "batch"])
@pytest.mark.parametrize("who", list(NON_ADMINS))
def test_non_admin_gets_no_private_fields(make_client, fetch, who):
    client = make_client(NON_ADMINS[who])
    report = fetch(client)

    keys = set(_walk_keys(report))
    for key in PRIVATE_KEYS:
        assert key not in keys, (key, report)
    text = json.dumps(report)
    for host in INTERNAL_HOSTS:
        assert host not in text, (host, report)
    assert "alice@example.com" not in text
    assert "sk-test-not-real" not in text

    # Same cut as the ticker route gives the same caller.
    ticker = _ticker_report(client)
    assert report["resources"] == ticker["resources"]
    assert report["agent_steps"] == ticker["agent_steps"]

    # What the app's own agents read is kept.
    assert report["content"] == CONTENT
    assert report["recommendation"] == "BUY"
    assert report["confidence"] == "high"
    assert report["tps_plan"] == TPS_PLAN


@pytest.mark.parametrize("fetch", [_single, _batch], ids=["single", "batch"])
def test_admin_gets_full_data(make_client, fetch):
    report = fetch(make_client(ADMIN))

    assert report["resources"] == [FAILED_RESOURCE]
    assert {s["agent"]: s for s in report["agent_steps"]} == {
        "market_analyst": FAILED_STEP, "trader": OK_STEP,
    }
    assert report["cost_usd"] == 0.17
    assert report["total_tokens"] == 1200
    assert report["content"] == CONTENT
    assert report["recommendation"] == "BUY"
    assert report["tps_plan"] == TPS_PLAN


# The public API docs are for API-key (non-admin) users and show captured real
# output, so the stored examples must look like what those users get (T-340).
DOCS_PRIVATE_KEYS = set(PRIVATE_REPORT_FIELDS) | {
    "tool_output", "tool_output_preview", "message_preview", "usage",
    "observation_preview", "extra", "tool_args", "tool_calls",
}


def _all_keys(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from _all_keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _all_keys(inner)


@pytest.mark.parametrize("example_key", ["reports", "reports_batch"])
def test_docs_examples_show_non_admin_shape(example_key):
    from api_docs_examples import EXAMPLES

    keys = set(_all_keys(EXAMPLES[example_key]))
    assert not keys & DOCS_PRIVATE_KEYS
    # Guard against the check passing only because the example lost its reports.
    assert "agent_steps" in keys and "resources" in keys

    example = EXAMPLES[example_key]
    runs = [example] if example_key == "reports" else list(example["tickers"].values())
    step_allowed = set(PUBLIC_STEP_FIELDS) | {"output_preview"}
    resource_allowed = set(PUBLIC_RESOURCE_FIELDS) | {"tool_input"}
    for run in runs:
        for report in run["reports"].values():
            for step in report.get("agent_steps", []):
                assert set(step) <= step_allowed
            for res in report.get("resources", []):
                assert set(res) <= resource_allowed
                assert set(res.get("tool_input", {})) <= set(PUBLIC_RESOURCE_TOOL_INPUT)


def test_skill_md_lists_non_admin_report_fields():
    """SKILL.md's field lists come from the allowlists, so they can't drift."""
    skill = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
    section = skill[skill.index("## Report access"):skill.index("## AI analysis")]
    for name in (*PUBLIC_STEP_FIELDS, *PUBLIC_RESOURCE_FIELDS, *PUBLIC_RESOURCE_TOOL_INPUT):
        assert f"`{name}`" in section, name
    for name in (*PRIVATE_REPORT_FIELDS, *DOCS_PRIVATE_KEYS):
        assert f"`{name}`" in section, name
    assert "Admins only" in section and "**Admin-only**" in section
