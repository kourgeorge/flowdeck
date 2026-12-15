"""analysis_date must be today (UTC, one day either side) on analysis start and the admin sync.

The fundamentals and valuation tools ignore curr_date and read today's live data,
so a past date such as 2026-02-14 used to give a report labelled February but
built on today's prices, which then became the ticker's latest report.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app_services
import database
from auth import get_current_admin_user, get_current_user
from routers import analyses
from services import token_service

MESSAGE = "analysis_date must be today; past or future dates are not supported"


def _day(offset):
    return (datetime.now(timezone.utc).date() + timedelta(days=offset)).isoformat()


@pytest.fixture
def ctx(monkeypatch):
    service = Mock()
    service.get_running_analysis_run_id.return_value = None
    service.start_analysis.return_value = (42, False)
    gateway = Mock()
    gateway.get_quote.return_value = {"price": 1.0}
    charges = []
    sync_calls = []
    monkeypatch.setattr(app_services, "get_analysis_service", lambda: service)
    monkeypatch.setattr(analyses, "get_data_gateway", lambda: gateway)
    monkeypatch.setattr(analyses, "remember_main_loop", lambda: None)
    monkeypatch.setattr(
        token_service, "deduct_for_analysis",
        lambda user_id, ticker, db: charges.append(ticker) or (True, 42),
    )
    monkeypatch.setattr(analyses, "get_missing_and_skipped",
                        lambda d: sync_calls.append(d) or (["AAPL"], []))
    monkeypatch.setattr(analyses, "run_sync_major_tickers_background",
                        lambda d, _service: sync_calls.append(("background", d)))
    app = FastAPI()
    app.include_router(analyses.router)
    user = SimpleNamespace(id=1, email="t@example.com", is_admin=True)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_admin_user] = lambda: user
    app.dependency_overrides[database.get_db] = lambda: None
    return SimpleNamespace(client=TestClient(app), service=service, charges=charges, sync_calls=sync_calls)


@pytest.mark.parametrize("bad", ["2026-02-14", "2020-01-01", _day(-3), _day(3), _day(-2), _day(2)])
def test_start_refuses_dates_other_than_today(ctx, bad):
    r = ctx.client.post("/api/analyses/start", json={"ticker": "AAPL", "analysis_date": bad})
    assert r.status_code == 422, r.text
    assert r.json() == {"detail": MESSAGE}
    assert ctx.charges == []
    ctx.service.start_analysis.assert_not_called()


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_start_accepts_today_and_one_day_either_side(ctx, offset):
    day = _day(offset)
    r = ctx.client.post("/api/analyses/start", json={"ticker": "AAPL", "analysis_date": day})
    assert r.status_code == 200, r.text
    assert r.json()["date"] == day
    assert ctx.charges == ["AAPL"]
    assert ctx.service.start_analysis.call_args.kwargs["analysis_date"] == day


def test_start_without_date_means_today(ctx):
    r = ctx.client.post("/api/analyses/start", json={"ticker": "AAPL"})
    assert r.status_code == 200, r.text
    assert r.json()["date"] == datetime.now().strftime("%Y-%m-%d")
    assert ctx.charges == ["AAPL"]


def test_malformed_date_keeps_the_format_message(ctx):
    r = ctx.client.post("/api/analyses/start", json={"ticker": "AAPL", "analysis_date": "2026-2-14"})
    assert r.status_code == 422
    assert r.json() == {"detail": "analysis_date must be YYYY-MM-DD"}


@pytest.mark.parametrize("bad", ["2026-02-14", _day(-3), _day(3)])
def test_admin_sync_refuses_dates_other_than_today(ctx, bad):
    r = ctx.client.post("/api/sync/major-stocks", json={"analysis_date": bad})
    assert r.status_code == 422, r.text
    assert r.json() == {"detail": MESSAGE}
    assert ctx.sync_calls == []


def test_admin_sync_accepts_today(ctx):
    r = ctx.client.post("/api/sync/major-stocks", json={"analysis_date": _day(0)})
    assert r.status_code == 200, r.text
    assert ctx.sync_calls == [_day(0), ("background", _day(0))]
