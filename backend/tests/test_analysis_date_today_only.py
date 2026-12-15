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
    assert r.json()["date"] == datetime.now(timezone.utc).date().isoformat()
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


# --- Shared helper and the standalone runner (T-425) ---------------------------

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_analysis_standalone as standalone
from utils.dates import ANALYSIS_DATE_NOT_TODAY, is_analysis_date_today, today_utc_iso


def test_shared_message_is_the_route_message():
    assert ANALYSIS_DATE_NOT_TODAY == MESSAGE
    assert analyses.ANALYSIS_DATE_NOT_TODAY == MESSAGE


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_helper_accepts_today_and_one_day_either_side(offset):
    assert is_analysis_date_today(_day(offset))


@pytest.mark.parametrize("bad", ["2024-05-10", "2026-02-14", _day(-2), _day(2), _day(-30)])
def test_helper_refuses_other_dates(bad):
    assert not is_analysis_date_today(bad)


def _standalone_argv(*extra):
    return ["--ticker", "nvda", "--info-service-url", "http://127.0.0.1:1", *extra]


@pytest.mark.parametrize("bad", ["2024-05-10", _day(-2), _day(3)])
def test_standalone_refuses_old_date_before_saving(monkeypatch, capsys, bad):
    saved = []
    monkeypatch.setattr(token_service, "record_analysis_run", lambda *a: saved.append(a) or 1)
    monkeypatch.setattr(standalone, "init_db", lambda: saved.append("init_db"))
    monkeypatch.setattr(standalone, "save_report", lambda *a, **k: saved.append("report"))
    monkeypatch.setattr(sys, "argv", ["run_analysis_standalone.py", *_standalone_argv("--analysis-date", bad)])
    with pytest.raises(SystemExit) as exc:
        standalone.main()
    assert exc.value.code == 2
    assert MESSAGE in capsys.readouterr().err
    assert saved == []


def test_standalone_refuses_malformed_date():
    with pytest.raises(SystemExit):
        standalone.parse_args(_standalone_argv("--analysis-date", "2026-2-14"))


def test_standalone_date_defaults_to_today_utc():
    args = standalone.parse_args(_standalone_argv())
    assert args.analysis_date == today_utc_iso()
    assert args.ticker == "NVDA"


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_standalone_accepts_today_and_one_day_either_side(offset):
    args = standalone.parse_args(_standalone_argv("--analysis-date", _day(offset)))
    assert args.analysis_date == _day(offset)


class _ClockAheadOfUtc(datetime):
    """23:30 UTC on 2026-12-16 on a server whose local clock already reads the 17th."""

    @classmethod
    def now(cls, tz=None):
        utc = datetime(2026, 12, 16, 23, 30, tzinfo=timezone.utc)
        if tz is None:
            return datetime(2026, 12, 17, 1, 30)  # local time, e.g. UTC+2
        return utc.astimezone(tz)


def test_start_default_date_is_today_in_utc_not_local(ctx, monkeypatch):
    import utils.dates

    monkeypatch.setattr(utils.dates, "datetime", _ClockAheadOfUtc)
    # The route used to read the local clock through its own datetime import.
    monkeypatch.setattr(analyses, "datetime", _ClockAheadOfUtc, raising=False)
    r = ctx.client.post("/api/analyses/start", json={"ticker": "AAPL"})
    assert r.status_code == 200, r.text
    assert ctx.service.start_analysis.call_args.kwargs["analysis_date"] == "2026-12-16"
