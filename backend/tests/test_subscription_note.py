"""The private watchlist note ("why I hold this") on PATCH/GET /api/subscriptions.

The note is the user's own text, so besides the save/clear rules it must never
show up on the public routes: /api/share/{token} and /api/tickers/{ticker}.
"""
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
import database
from auth import get_current_user_optional
from database import get_db
from models.db_models import Execution, Report, Subscription, User
from routers import share, subscriptions, tickers
from services import report_service
from services.share_service import encode_share_token

SECRET_NOTE = "secret-thesis-zq81: services margin, sell if iPhone units fall"


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'note.sqlite'}", connect_args={"check_same_thread": False}
    )
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with sessions() as db:
        user = User(email="a@example.com", name="A")
        db.add(user)
        db.flush()
        db.add(Execution(id=1, execution_type="ticker", subject_type="ticker", subject_id="AAPL",
                         creator_id=user.id, status="completed", created_at=datetime(2026, 11, 10)))
        db.add(Report(execution_id=1, report_type="market_report", content="AAPL market view"))
        db.commit()
        subject, user_id = user.auth_subject, user.id

    def _db():
        session = sessions()
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(subscriptions, "notify_admin_new_subscription", lambda **k: None)
    monkeypatch.setattr(subscriptions, "send_subscription_confirmation", lambda **k: None)
    app = FastAPI()
    app.include_router(subscriptions.router)
    app.dependency_overrides[get_db] = _db
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {auth.create_access_token(subject)}"}
    assert client.post("/api/subscriptions", json={"ticker": "AAPL"}, headers=headers).status_code == 201
    return SimpleNamespace(
        client=client, headers=headers, sessions=sessions, user_id=user_id,
        engine=engine, db=_db, monkeypatch=monkeypatch,
    )


def _patch(env, body):
    return env.client.patch("/api/subscriptions/AAPL", json=body, headers=env.headers)


def _listed_note(env):
    rows = env.client.get("/api/subscriptions", headers=env.headers).json()["subscriptions"]
    return rows[0]["note"]


def test_patch_note_saves_and_get_returns_it(env):
    r = _patch(env, {"note": "x"})
    assert r.status_code == 200
    assert r.json()["note"] == "x"
    assert _listed_note(env) == "x"


def test_new_subscription_has_no_note(env):
    assert _listed_note(env) is None


def test_note_over_500_chars_is_422_and_keeps_old_note(env):
    _patch(env, {"note": "keep me"})
    assert _patch(env, {"note": "a" * 500}).status_code == 200
    _patch(env, {"note": "keep me"})
    r = _patch(env, {"note": "a" * 501})
    assert r.status_code == 422
    assert _listed_note(env) == "keep me"


@pytest.mark.parametrize("empty", ["", "   ", None])
def test_empty_note_clears_it(env, empty):
    _patch(env, {"note": "x"})
    r = _patch(env, {"note": empty})
    assert r.status_code == 200
    assert r.json()["note"] is None
    assert _listed_note(env) is None


def test_patch_with_only_email_updates_leaves_note_alone(env):
    _patch(env, {"note": "x"})
    r = _patch(env, {"email_updates": False})
    assert r.status_code == 200
    assert r.json()["email_updates"] is False
    assert r.json()["note"] == "x"
    assert _listed_note(env) == "x"


def test_patch_with_only_note_leaves_email_updates_alone(env):
    _patch(env, {"email_updates": False})
    r = _patch(env, {"note": "x"})
    assert r.json()["email_updates"] is False


def test_patch_note_on_unfollowed_ticker_is_404(env):
    r = env.client.patch("/api/subscriptions/MSFT", json={"note": "x"}, headers=env.headers)
    assert r.status_code == 404


def test_migration_adds_note_column_to_existing_db(env):
    from schema_migrations import migrate

    with env.engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE subscriptions DROP COLUMN note")
    migrate(env.engine)
    migrate(env.engine)
    assert "note" in {c["name"] for c in inspect(env.engine).get_columns("subscriptions")}
    assert _listed_note(env) is None


def test_share_and_ticker_page_never_contain_note(env):
    _patch(env, {"note": SECRET_NOTE})
    with env.sessions() as db:
        assert db.query(Subscription).one().note == SECRET_NOTE
    mp = env.monkeypatch

    # Share link of the owner's own AAPL run.
    mp.setenv("SHARE_SECRET_KEY", Fernet.generate_key().decode())
    mp.setattr(share, "SessionLocal", env.sessions)
    mp.setattr(share, "get_data_gateway", lambda: SimpleNamespace(
        get_reports_with_scores=lambda execution_id, execution_type=None: {"market_report": "AAPL market view"},
        get_company_info=lambda ticker: {"name": "Apple Inc."},
    ))
    share_app = FastAPI()
    share_app.include_router(share.router)
    r = TestClient(share_app).get(f"/api/share/{encode_share_token(1)}")
    assert r.status_code == 200
    assert "zq81" not in r.text

    # Ticker page, viewed by the note's owner.
    mp.setattr(report_service, "SessionLocal", env.sessions)
    svc = report_service.ReportService()
    mp.setattr(tickers, "get_data_gateway", lambda: SimpleNamespace(
        get_analysis_run_for_date=svc.get_analysis_run_for_date,
        get_reports_with_scores=svc.get_reports_with_scores,
        get_quote=lambda ticker: {
            "ticker": ticker, "current_price": 100.0, "daily_change": 1.0,
            "daily_change_percent": 1.0, "market_status": "REGULAR", "currency": "USD",
            "last_update_time": "2026-11-01T15:30:00Z",
        },
        get_latest_execution_for_ticker=svc.get_latest_execution_for_ticker,
        get_reports_for_run=svc.get_reports_for_run,
        get_historical_analyses=svc.get_historical_analyses,
    ))
    mp.setattr(tickers, "get_share_url", lambda run_id: None)
    import services.data_cache as data_cache
    mp.setattr(data_cache, "get_running_analysis_run_id_for_ticker", lambda *a: None)
    ticker_app = FastAPI()
    ticker_app.include_router(tickers.router)
    ticker_app.dependency_overrides[get_db] = env.db
    ticker_app.dependency_overrides[get_current_user_optional] = (
        lambda: SimpleNamespace(id=env.user_id, is_admin=False)
    )
    client = TestClient(ticker_app)
    for path in ("/api/tickers/AAPL", "/api/tickers/AAPL/reports/1"):
        r = client.get(path)
        assert r.status_code == 200, (path, r.text)
        assert "zq81" not in r.text
