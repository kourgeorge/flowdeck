"""The on-demand brief's email must not block the event loop.

deliver_daily_digest_email_to_user is a blocking SMTP send (30 s timeout, then a
15 s API fallback). It used to run on the loop, so a slow mail server froze
every other request in the single backend process while a brief was emailed.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_engine.briefing_agent as briefing_agent
import database
from auth import get_current_user
from routers import digest as digest_router
from services import email_service, info_fetcher, report_service, token_service


@pytest.fixture(autouse=True)
def _today_is_fixed_day(monkeypatch):
    # GET /api/digest makes briefs only for today (T-553); pin "today" to the
    # fixed date these tests use.
    monkeypatch.setattr(digest_router, "_today_for_timezone", lambda _tz: "2026-11-16")


def _result():
    return SimpleNamespace(
        narrative="Markets were calm.",
        what_to_watch="CPI on Thursday.",
        digest_date="2026-11-16",
        priority_tickers=["AAPL"],
        important_events=[],
        span_type="daily",
        span_label="Daily",
        references=[],
        resources=None,
        agent_steps=None,
        focus_snapshot=None,
    )


def _patch(monkeypatch, send):
    calls = {"status": [], "refunds": [], "saved": [], "emails": []}
    monkeypatch.setattr(token_service, "deduct_for_digest", lambda user_id, subject_id, db: (True, 42))
    monkeypatch.setattr(briefing_agent, "run_digest", lambda **kw: _result())
    monkeypatch.setattr(info_fetcher, "get_info_fetcher", lambda: None)
    monkeypatch.setattr(
        report_service, "save_report", lambda execution_id, report_type, **kw: calls["saved"].append(execution_id)
    )
    monkeypatch.setattr(
        report_service,
        "update_execution_status",
        lambda execution_id, status, **kw: calls["status"].append((execution_id, status)),
    )

    def _refund(execution_id, db):
        calls["refunds"].append(execution_id)
        return True

    monkeypatch.setattr(token_service, "refund_for_failed_digest", _refund)

    def _send(execution_id, user_email):
        calls["emails"].append((execution_id, user_email))
        return send()

    monkeypatch.setattr(email_service, "deliver_daily_digest_email_to_user", _send)
    monkeypatch.setattr(digest_router, "get_share_url", lambda execution_id: None)
    return calls


def _app():
    app = FastAPI()
    app.include_router(digest_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, email="u@example.com")
    app.dependency_overrides[database.get_db] = lambda: None

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    return app


def test_slow_email_does_not_block_other_requests(monkeypatch):
    calls = _patch(monkeypatch, send=lambda: time.sleep(2) or email_service.SENT)
    app = _app()

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            brief = asyncio.create_task(client.get("/api/digest", params={"date": "2026-11-16"}))
            # The clock starts before waiting for the send: a send on the loop
            # would stall this wait itself, so timing only the ping would miss it.
            started = time.perf_counter()
            for _ in range(200):
                if calls["emails"]:
                    break
                await asyncio.sleep(0.01)
            assert calls["emails"], "brief never reached the email send"
            ping = await client.get("/ping")
            ping_seconds = time.perf_counter() - started
            return await brief, ping, ping_seconds

    brief, ping, ping_seconds = asyncio.run(scenario())

    assert ping.status_code == 200
    assert ping_seconds < 1.0, f"/ping took {ping_seconds:.2f}s while the email was sending"
    assert brief.status_code == 200, brief.text
    assert brief.json()["execution_id"] == 42
    assert calls["emails"] == [(42, "u@example.com")]


def test_failing_email_still_returns_brief(monkeypatch):
    def _boom():
        raise RuntimeError("smtp down")

    calls = _patch(monkeypatch, send=_boom)
    app = _app()

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.get("/api/digest", params={"date": "2026-11-16"})

    r = asyncio.run(scenario())

    assert r.status_code == 200, r.text
    assert r.json()["execution_id"] == 42
    assert r.json()["emailed"] == "failed"
    assert calls["status"] == [(42, "completed")]
    assert calls["saved"] == [42]
    assert calls["refunds"] == []
