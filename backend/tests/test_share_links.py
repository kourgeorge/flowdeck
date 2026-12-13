"""GET /api/share/{token} is the one route that serves report content with no login.

Anyone holding a token can read the report behind it, including a user's
private daily brief, so every bad or half-broken input must end in a clean
404 (never a 500 that leaks a traceback, never the wrong report).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database
from models.db_models import Execution, Report, User
from routers import share
from services.share_service import encode_share_token

CREATED = datetime(2026, 11, 10, 9, 30)
AAPL_REPORTS = {"final_trade_decision": "BUY AAPL on strong services growth"}


class FakeGateway:
    def __init__(self, reports=None, company_info=None, info_error=None):
        self.reports = AAPL_REPORTS if reports is None else reports
        self.company_info = company_info if company_info is not None else {"name": "Apple Inc."}
        self.info_error = info_error

    def get_reports_with_scores(self, execution_id, execution_type=None):
        return self.reports

    def get_company_info(self, ticker):
        if self.info_error:
            raise self.info_error
        return self.company_info


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHARE_SECRET_KEY", Fernet.generate_key().decode())
    engine = create_engine(f"sqlite:///{tmp_path / 'share.sqlite'}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(share, "SessionLocal", sessions)

    db = sessions()
    alice = User(email="alice@example.com")
    db.add(alice)
    db.flush()
    db.add_all([
        Execution(id=1, execution_type="ticker", subject_type="ticker", subject_id="aapl",
                  creator_id=alice.id, status="completed", created_at=CREATED),
        Execution(id=2, execution_type="daily_digest", subject_type="user_date", subject_id=f"{alice.id}:2026-11-10",
                  creator_id=alice.id, status="completed", created_at=CREATED),
        Execution(id=3, execution_type="chat", subject_type="user", subject_id=str(alice.id),
                  creator_id=alice.id, status="completed", created_at=CREATED),
        # A digest run that never wrote its Report row (e.g. it failed half-way).
        Execution(id=4, execution_type="daily_digest", subject_type="user_date", subject_id=f"{alice.id}:2026-11-09",
                  creator_id=alice.id, status="failed", created_at=CREATED),
        Execution(id=5, execution_type="daily_digest", subject_type="user_date", subject_id=f"{alice.id}:2026-11-08",
                  creator_id=alice.id, status="completed", created_at=CREATED),
        # Ticker runs that never finished: their reports are half-written.
        Execution(id=61, execution_type="ticker", subject_type="ticker", subject_id="AAPL",
                  creator_id=alice.id, status="failed", created_at=CREATED),
        Execution(id=62, execution_type="ticker", subject_type="ticker", subject_id="AAPL",
                  creator_id=alice.id, status="running", created_at=CREATED),
    ])
    db.add(Report(
        execution_id=2, report_type="daily_digest", content="Markets were mixed today.",
        metadata_json=json.dumps({
            "what_to_watch": "Fed minutes tomorrow.",
            "digest_date": "2026-11-10",
            "span_type": "weekly",
            "span_label": "Weekly",
            "priority_tickers": ["AAPL", "MSFT"],
            "important_events": [{"title": "CPI print"}],
        }),
    ))
    db.add(Report(execution_id=5, report_type="daily_digest", content="Short brief.", metadata_json="{not json"))
    db.commit()
    db.close()

    def _client(gateway=None):
        gw = gateway or FakeGateway()
        monkeypatch.setattr(share, "get_data_gateway", lambda: gw)
        app = FastAPI()
        app.include_router(share.router)
        return TestClient(app, raise_server_exceptions=False)

    return SimpleNamespace(client=_client, sessions=sessions)


def _get(client, execution_id):
    token = encode_share_token(execution_id)
    assert token
    return client.get(f"/api/share/{token}")


def test_garbage_token_is_invalid_link(env):
    r = env.client().get("/api/share/not-a-token")
    assert r.status_code == 404
    assert r.json()["detail"] == "Invalid or expired link"


def test_non_ascii_token_is_404_not_500(env):
    r = env.client().get("/api/share/tökén-☃")
    assert r.status_code == 404
    assert r.json()["detail"] == "Invalid or expired link"


def test_token_signed_with_key_but_not_an_object_is_404(env):
    import os

    fernet = Fernet(os.environ["SHARE_SECRET_KEY"].encode())
    token = fernet.encrypt(b"[1, 2]").decode()
    r = env.client().get(f"/api/share/{token}")
    assert r.status_code == 404
    assert r.json()["detail"] == "Invalid or expired link"


def test_token_with_boolean_id_is_404_not_execution_1(env):
    import os

    fernet = Fernet(os.environ["SHARE_SECRET_KEY"].encode())
    token = fernet.encrypt(b'{"e": true}').decode()
    r = env.client().get(f"/api/share/{token}")
    assert r.status_code == 404
    assert r.json()["detail"] == "Invalid or expired link"


def test_token_from_another_key_is_invalid_link(env):
    other = Fernet(Fernet.generate_key()).encrypt(b'{"e": 2}').decode()
    r = env.client().get(f"/api/share/{other}")
    assert r.status_code == 404
    assert r.json()["detail"] == "Invalid or expired link"


def test_unset_share_key_rejects_every_token(env, monkeypatch):
    token = encode_share_token(2)
    monkeypatch.delenv("SHARE_SECRET_KEY")
    r = env.client().get(f"/api/share/{token}")
    assert r.status_code == 404
    assert r.json()["detail"] == "Invalid or expired link"


def test_unknown_execution_id_is_report_not_found(env):
    r = _get(env.client(), 999)
    assert r.status_code == 404
    assert r.json()["detail"] == "Report not found"


def test_execution_type_without_resolver_is_404(env):
    r = _get(env.client(), 3)
    assert r.status_code == 404
    assert "chat" in r.json()["detail"]


def test_daily_digest_without_report_row_is_404(env):
    r = _get(env.client(), 4)
    assert r.status_code == 404
    assert r.json()["detail"] == "Report not found"


def test_daily_digest_with_broken_metadata_uses_defaults(env):
    r = _get(env.client(), 5)
    assert r.status_code == 200
    body = r.json()
    assert body["narrative"] == "Short brief."
    assert body["span_type"] == "daily"
    assert body["span_label"] == "Daily"
    assert body["priority_tickers"] == []
    assert body["agent_steps"] == []
    assert body["important_events"] == []


def test_ticker_with_no_reports_is_404(env):
    r = _get(env.client(FakeGateway(reports={})), 1)
    assert r.status_code == 404
    assert r.json()["detail"] == "Report not found"


def test_ticker_company_info_failure_still_returns_report(env):
    r = _get(env.client(FakeGateway(info_error=RuntimeError("info service down"))), 1)
    assert r.status_code == 200
    body = r.json()
    assert body["company_name"] is None
    assert body["reports"] == AAPL_REPORTS


def test_valid_ticker_token_returns_report(env):
    r = _get(env.client(), 1)
    assert r.status_code == 200
    assert r.json() == {
        "type": "ticker",
        "ticker": "AAPL",
        "company_name": "Apple Inc.",
        "execution_id": 1,
        "report_date": "2026-11-10",
        "reports": AAPL_REPORTS,
    }


PARTIAL_REPORTS = {"market_report": "Half-written market section", "news_report": "Half-written news"}


@pytest.mark.parametrize("execution_id", [61, 62], ids=["failed", "running"])
def test_unfinished_ticker_run_is_report_not_found(env, execution_id):
    # The gateway would happily return partial sections; the status check must
    # refuse before they are loaded, with the same answer as a missing report.
    r = _get(env.client(FakeGateway(reports=PARTIAL_REPORTS)), execution_id)
    assert r.status_code == 404
    assert r.json() == _get(env.client(), 999).json() == {"detail": "Report not found"}
    assert "Half-written" not in r.text


def _reports_api(env, monkeypatch):
    from auth import get_current_user
    from routers import data_api
    from services import report_service

    monkeypatch.setattr(report_service, "SessionLocal", env.sessions)
    monkeypatch.setattr(data_api, "SessionLocal", env.sessions)
    svc = report_service.ReportService()
    gateway = SimpleNamespace(
        get_analysis_run_for_date=svc.get_analysis_run_for_date,
        get_latest_execution_for_ticker=svc.get_latest_execution_for_ticker,
        get_reports_with_scores=lambda ex_id, execution_type: dict(PARTIAL_REPORTS),
    )
    monkeypatch.setattr(data_api, "get_data_gateway", lambda: gateway)
    app = FastAPI()
    app.include_router(data_api.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, is_admin=True)
    return TestClient(app)


@pytest.mark.parametrize("execution_id", [61, 62], ids=["failed", "running"])
def test_reports_api_gives_no_share_url_for_unfinished_run(env, monkeypatch, execution_id):
    r = _reports_api(env, monkeypatch).get("/api/data/reports/AAPL", params={"date": str(execution_id)})
    assert r.status_code == 200
    body = r.json()
    # The run itself still opens (admins inspect failed runs this way)...
    assert body["report_run_id"] == execution_id
    # ...but no public link is handed out for it.
    assert body["share_url"] is None


def test_reports_api_still_gives_share_url_for_completed_run(env, monkeypatch):
    db = env.sessions()
    db.add(Execution(id=63, execution_type="ticker", subject_type="ticker", subject_id="AAPL",
                     creator_id=1, status="completed", created_at=CREATED))
    db.commit()
    db.close()
    r = _reports_api(env, monkeypatch).get("/api/data/reports/AAPL", params={"date": "63"})
    assert r.status_code == 200
    share_url = r.json()["share_url"]
    assert share_url
    token = share_url.rsplit("/r/", 1)[-1]
    assert env.client().get(f"/api/share/{token}").status_code == 200


def test_valid_daily_digest_token_returns_brief(env):
    r = _get(env.client(), 2)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "digest"
    assert body["execution_id"] == 2
    assert body["narrative"] == "Markets were mixed today."
    assert body["what_to_watch"] == "Fed minutes tomorrow."
    assert body["digest_date"] == "2026-11-10"
    assert body["span_type"] == "weekly"
    assert body["span_label"] == "Weekly"
    assert body["priority_tickers"] == ["AAPL", "MSFT"]
    assert body["important_events"] == [{"title": "CPI print"}]


# Text that must never reach the public share reply: it comes from the
# owner's private profile (via the prompt) or from raw provider errors.
SECRET_EMAIL = "owner.private@example.com"
SECRET_DOB = "1984-03-17"
SECRET_URL = "http://litellm.internal.svc:4000/v1/chat/completions"
LEAKY_PROMPT = f"You are writing a brief.\nUser: email={SECRET_EMAIL} date_of_birth={SECRET_DOB} is_admin=true"


def _leaky_steps():
    return [
        {"agent": "Focus Selector", "phase": "analysis", "kind": "llm_call", "status": "completed",
         "summary": "Focus Selector chose digest focus tickers", "message_preview": LEAKY_PROMPT,
         "output_preview": "AAPL, MSFT", "observation_preview": LEAKY_PROMPT,
         "tool_args": {"q": SECRET_EMAIL}, "tool_calls": [{"name": "web_search", "args": {"q": SECRET_DOB}}],
         "usage": {"cost_usd": 0.12}, "extra": {"raw_focus_tickers": ["AAPL"]},
         "captured_at": "2026-11-10T09:00:00+00:00"},
        {"agent": "Market Interpreter", "phase": "analysis", "kind": "llm_call", "status": "failed",
         "summary": "Market Interpreter failed", "message_preview": LEAKY_PROMPT,
         "output_preview": {"summary": f"(Market summary unavailable: 500 from {SECRET_URL})"},
         "extra": {"error": f"InternalServerError: 500 from {SECRET_URL}"},
         "captured_at": "2026-11-10T09:01:00+00:00"},
    ]


def _assert_no_leak(text):
    for secret in (SECRET_EMAIL, SECRET_DOB, SECRET_URL, "is_admin", "cost_usd"):
        assert secret not in text


def test_shared_brief_hides_prompts_errors_and_profile_data(env, tmp_path):
    db = share.SessionLocal()
    db.add(Execution(id=6, execution_type="daily_digest", subject_type="user_date", subject_id="1:2026-11-07",
                     creator_id=1, status="completed", created_at=CREATED))
    db.add(Report(execution_id=6, report_type="daily_digest", content="Brief.",
                  metadata_json=json.dumps({"agent_steps": _leaky_steps()})))
    db.commit()
    db.close()

    r = _get(env.client(), 6)
    assert r.status_code == 200
    _assert_no_leak(r.text)
    steps = r.json()["agent_steps"]
    # The timeline itself is still there, minus the private fields.
    assert [s["agent"] for s in steps] == ["Focus Selector", "Market Interpreter"]
    assert steps[0]["output_preview"] == "AAPL, MSFT"
    assert "output_preview" not in steps[1]
    for s in steps:
        for field in ("message_preview", "extra", "observation_preview", "tool_args", "tool_calls", "usage"):
            assert field not in s


def test_shared_ticker_report_hides_step_prompts_and_errors(env):
    reports = {"final_trade_decision": {"content": "BUY", "agent_steps": _leaky_steps()}}
    r = _get(env.client(FakeGateway(reports=reports)), 1)
    assert r.status_code == 200
    _assert_no_leak(r.text)
    body = r.json()["reports"]["final_trade_decision"]
    assert body["content"] == "BUY"
    assert len(body["agent_steps"]) == 2


PRIVATE_BRIEF_TEXT = "PRIVATE earlier brief text"
WATCHLIST_ONLY = "SECRETCO"


def _brief_resources():
    return [
        {"type": "digest_ticker_context", "title": "AAPL analysis snapshot", "ticker": "AAPL",
         "tool_name": "digest_ticker_context_snapshot",
         "tool_input": {"ticker": "AAPL", "curr_date": "2026-11-07", "note": SECRET_EMAIL},
         "tool_output": {"ticker": "AAPL", "quote": {"price": 200}},
         "tool_output_preview": '{"ticker": "AAPL"}', "captured_at": "2026-11-07T09:00:00+00:00"},
        # A snapshot for a watchlist ticker the brief does not show.
        {"type": "digest_ticker_context", "title": f"{WATCHLIST_ONLY} analysis snapshot", "ticker": WATCHLIST_ONLY,
         "tool_output": {"ticker": WATCHLIST_ONLY}, "tool_output_preview": WATCHLIST_ONLY},
        {"type": "digest_market_context", "title": "Market context snapshot",
         "tool_name": "digest_market_context_snapshot", "tool_input": {"curr_date": "2026-11-07"},
         "tool_output": {"portfolio_tickers": ["AAPL", WATCHLIST_ONLY], "priority_tickers": ["AAPL"],
                         "market_movers": {"gainers": ["NVDA"]}, "global_news": "Fed holds rates",
                         "user_note": SECRET_EMAIL},
         "tool_output_preview": f'{{"portfolio_tickers": ["AAPL", "{WATCHLIST_ONLY}"]}}'},
        {"type": "recent_digest_briefs", "title": "Recent digest history snapshot",
         "tool_output": [{"narrative": PRIVATE_BRIEF_TEXT, "priority_tickers": [WATCHLIST_ONLY]}],
         "tool_output_preview": PRIVATE_BRIEF_TEXT},
        # A resource type nobody has marked public yet stays private.
        {"type": "user_profile_snapshot", "tool_output_preview": SECRET_DOB},
    ]


def test_shared_brief_drops_earlier_briefs_and_watchlist(env):
    db = share.SessionLocal()
    db.add(Execution(id=7, execution_type="daily_digest", subject_type="user_date", subject_id="1:2026-11-07",
                     creator_id=1, status="completed", created_at=CREATED))
    db.add(Report(execution_id=7, report_type="daily_digest", content="AAPL rallied on services.",
                  metadata_json=json.dumps({
                      "what_to_watch": "AAPL earnings Thursday.",
                      "priority_tickers": ["AAPL"],
                      "references": [{"label": "Reuters AAPL", "url": "https://reuters.com/a",
                                      "debug": SECRET_URL}],
                      "important_events": [{"ticker": "AAPL", "title": "AAPL guidance"},
                                           {"ticker": WATCHLIST_ONLY, "title": "watchlist event"}],
                      "resources": _brief_resources(),
                  })))
    db.commit()
    db.close()

    r = _get(env.client(), 7)
    assert r.status_code == 200
    for secret in (PRIVATE_BRIEF_TEXT, WATCHLIST_ONLY, SECRET_EMAIL, SECRET_DOB, SECRET_URL):
        assert secret not in r.text
    body = r.json()
    # The brief's own content is still there.
    assert body["narrative"] == "AAPL rallied on services."
    assert body["what_to_watch"] == "AAPL earnings Thursday."
    assert body["priority_tickers"] == ["AAPL"]
    assert body["references"] == [{"label": "Reuters AAPL", "url": "https://reuters.com/a"}]
    assert body["important_events"] == [{"ticker": "AAPL", "title": "AAPL guidance"}]
    assert [res["type"] for res in body["resources"]] == ["digest_ticker_context", "digest_market_context"]
    ticker_res, market_res = body["resources"]
    assert ticker_res["tool_output"] == {"ticker": "AAPL", "quote": {"price": 200}}
    assert ticker_res["tool_input"] == {"ticker": "AAPL", "curr_date": "2026-11-07"}
    assert market_res["tool_output"]["portfolio_tickers"] == ["AAPL"]
    assert market_res["tool_output"]["global_news"] == "Fed holds rates"


def test_shared_ticker_report_hides_cost_data(env):
    reports = {"final_trade_decision": {"content": "BUY", "cost_usd": 0.42, "input_tokens": 1000,
                                        "output_tokens": 50, "total_tokens": 1050,
                                        "resources": [{"type": "news", "ticker": "AAPL"}]}}
    r = _get(env.client(FakeGateway(reports=reports)), 1)
    assert r.status_code == 200
    body = r.json()["reports"]["final_trade_decision"]
    assert body == {"content": "BUY", "resources": [{"type": "news", "ticker": "AAPL"}]}


def test_shared_brief_cleans_ticker_snapshot_reports(env):
    # The brief's ticker snapshot embeds the ticker's full stock-analysis
    # reports (platform_reports), so it must get the same cleaning as the
    # ticker share route, and its stored preview (a dump of everything) must
    # not get through either.
    platform_reports = {"final_trade_decision": {
        "content": "BUY AAPL on services", "cost_usd": 0.42, "input_tokens": 1000,
        "output_tokens": 50, "total_tokens": 1050, "agent_steps": _leaky_steps(),
    }}
    snapshot = {"ticker": "AAPL", "quote": {"price": 200}, "platform_reports": platform_reports,
                "owner_note": SECRET_EMAIL}
    resources = [{"type": "digest_ticker_context", "title": "AAPL analysis snapshot", "ticker": "AAPL",
                  "tool_output": snapshot, "tool_output_preview": json.dumps(snapshot)}]
    db = share.SessionLocal()
    db.add(Execution(id=8, execution_type="daily_digest", subject_type="user_date", subject_id="1:2026-11-06",
                     creator_id=1, status="completed", created_at=CREATED))
    db.add(Report(execution_id=8, report_type="daily_digest", content="AAPL brief.",
                  metadata_json=json.dumps({"priority_tickers": ["AAPL"], "resources": resources})))
    db.commit()
    db.close()

    r = _get(env.client(), 8)
    assert r.status_code == 200
    _assert_no_leak(r.text)
    for field in ("message_preview", "extra", "usage", "input_tokens", "output_tokens", "total_tokens",
                  "owner_note"):
        assert field not in r.text
    res = r.json()["resources"][0]
    report = res["tool_output"]["platform_reports"]["final_trade_decision"]
    assert report["content"] == "BUY AAPL on services"
    assert [s["agent"] for s in report["agent_steps"]] == ["Focus Selector", "Market Interpreter"]
    assert res["tool_output"]["quote"] == {"price": 200}
    assert "BUY AAPL on services" in res["tool_output_preview"]


INTERNAL_ERROR = "Error: 500 Server Error for url: http://info-internal:9000/api/v1/news?ticker=AAPL"


def _error_report_resources():
    # A failed tool call: build_tool_resource_snapshots stores the error text
    # as the output, and global-news extraction pulls the error's URL out as
    # the resource link.
    return [
        {"type": "news", "ticker": "AAPL", "title": "Apple beats", "url": "https://reuters.com/apple",
         "description": "Reuters", "tool_name": "get_news",
         "tool_input": {"ticker": "AAPL", "curr_date": "2026-11-07", "query": INTERNAL_ERROR},
         "tool_output": INTERNAL_ERROR, "tool_output_preview": INTERNAL_ERROR,
         "captured_at": "2026-11-07T09:00:00+00:00"},
        {"type": "global_news", "title": "Global news", "url": "http://info-internal:9000/api/v1/news",
         "tool_output": {"error": INTERNAL_ERROR}},
        {"type": "global_news", "title": "Bad link", "url": "javascript:alert(1)"},
        {"type": "global_news", "title": "IP link", "url": "http://10.0.0.5/x"},
        "not a resource",
    ]


def _assert_report_resources_clean(resources):
    assert resources[0] == {
        "type": "news", "ticker": "AAPL", "title": "Apple beats", "url": "https://reuters.com/apple",
        "description": "Reuters", "tool_name": "get_news",
        "tool_input": {"ticker": "AAPL", "curr_date": "2026-11-07"},
        "captured_at": "2026-11-07T09:00:00+00:00",
    }
    assert resources[1:] == [{"type": "global_news", "title": "Global news"},
                             {"type": "global_news", "title": "Bad link"},
                             {"type": "global_news", "title": "IP link"}]


def test_shared_ticker_report_resources_drop_tool_output_and_internal_urls(env):
    reports = {"news_report": {"content": "News is good", "resources": _error_report_resources()}}
    r = _get(env.client(FakeGateway(reports=reports)), 1)
    assert r.status_code == 200
    for secret in ("info-internal", "500 Server Error", "javascript:", "10.0.0.5"):
        assert secret not in r.text
    body = r.json()["reports"]["news_report"]
    assert body["content"] == "News is good"
    _assert_report_resources_clean(body["resources"])


def test_shared_brief_snapshot_drops_errors_share_url_and_attention_score(env):
    snapshot = {
        "ticker": "AAPL", "quote": {"price": 200}, "attention_score": 7.5,
        "share_url": "https://flowdeck.app/share/private-token",
        "news": {"articles": [{"title": "Apple beats"}], "error": INTERNAL_ERROR},
        "fundamentals": {"pe": 30, "error": INTERNAL_ERROR},
        "event_summary": {"status": "error", "error": INTERNAL_ERROR},
        "platform_reports": {"news_report": {"content": "News is good",
                                             "resources": _error_report_resources()}},
    }
    resources = [{"type": "digest_ticker_context", "title": "AAPL analysis snapshot", "ticker": "AAPL",
                  "tool_output": snapshot, "tool_output_preview": json.dumps(snapshot)}]
    db = share.SessionLocal()
    db.add(Execution(id=9, execution_type="daily_digest", subject_type="user_date", subject_id="1:2026-11-05",
                     creator_id=1, status="completed", created_at=CREATED))
    db.add(Report(execution_id=9, report_type="daily_digest", content="AAPL brief.",
                  metadata_json=json.dumps({
                      "priority_tickers": ["AAPL"], "resources": resources,
                      "references": [{"label": "Internal", "url": "http://info-internal:9000/x"},
                                     {"label": "Reuters", "url": "https://reuters.com/a"}],
                  })))
    db.commit()
    db.close()

    r = _get(env.client(), 9)
    assert r.status_code == 200
    for secret in ("info-internal", "500 Server Error", "javascript:", "10.0.0.5",
                   "share_url", "private-token", "attention_score"):
        assert secret not in r.text
    body = r.json()
    assert body["references"] == [{"label": "Internal"}, {"label": "Reuters", "url": "https://reuters.com/a"}]
    res = body["resources"][0]
    out = res["tool_output"]
    assert out["quote"] == {"price": 200}
    assert out["news"] == {"articles": [{"title": "Apple beats"}]}
    assert out["fundamentals"] == {"pe": 30}
    assert out["event_summary"] == {"status": "error"}
    _assert_report_resources_clean(out["platform_reports"]["news_report"]["resources"])
    assert "Apple beats" in res["tool_output_preview"]


def test_report_resource_url_refused_when_it_is_our_service_host(env, monkeypatch):
    # An internal host with a dotted name would pass the shape checks, so the
    # configured service hosts are refused by name.
    monkeypatch.setenv("INFO_SERVICE_URL", "https://info.corp-flowdeck.com")
    reports = {"news_report": {"content": "x", "resources": [
        {"type": "global_news", "title": "t", "url": "https://info.corp-flowdeck.com/api/news"},
        {"type": "global_news", "title": "p", "url": "https://example.com:8443/a"},
    ]}}
    r = _get(env.client(FakeGateway(reports=reports)), 1)
    assert r.status_code == 200
    assert r.json()["reports"]["news_report"]["resources"] == [
        {"type": "global_news", "title": "t"}, {"type": "global_news", "title": "p"}]


def test_shared_step_with_error_status_hides_output():
    # self_contained_analyst marks a failed tool call status="error" (not
    # "failed") and builds its output from str(e); any case counts as failed.
    steps = share._public_agent_steps([
        {"agent": "news_analyst", "status": "Error",
         "output_preview": "HTTPConnectionPool(host='info-service.internal', port=8000)"},
        {"agent": "writer", "status": "completed", "output_preview": "AAPL looks strong"},
    ])
    by_agent = {s["agent"]: s for s in steps}
    assert "output_preview" not in by_agent["news_analyst"]
    assert by_agent["news_analyst"]["status"] == "Error"
    assert by_agent["writer"]["output_preview"] == "AAPL looks strong"
