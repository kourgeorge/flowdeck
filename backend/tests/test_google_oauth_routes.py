"""Route tests for the Google sign-in state guard in routers/users.py.

The state check in google_callback_route is the only thing stopping login
forgery (an attacker's code finished in the victim's browser) and replay of an
old callback URL. Earlier tests only called services.auth_service.google_callback
directly, so a regression in the cookie match or the one-time OAuthState delete
would have gone unnoticed. The Google code exchange is replaced with a fake so
no request leaves the machine.
"""

from __future__ import annotations

import hashlib
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base, get_db
from models.db_models import OAuthState
from routers import users as users_router

FRONTEND = "https://app.example.test"
HTTP_REDIRECT = "http://testserver/api/auth/google/callback"
HTTPS_REDIRECT = "https://api.example.test/api/auth/google/callback"
COOKIE = "flowdeck-oauth-state"


@pytest.fixture
def SessionLocal():
    engine = create_engine("sqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Session = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield Session
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture
def exchange_calls(monkeypatch):
    """Fake Google code exchange; the list records every call."""
    calls = []

    def fake_google_callback(code, db, client_id, client_secret, redirect_uri):
        calls.append(code)
        return SimpleNamespace(id=7, email="g&user@example.com"), "jwt-abc.def", True

    monkeypatch.setattr(users_router, "auth_google_callback", fake_google_callback)
    return calls


def _configure(monkeypatch, redirect_uri=HTTP_REDIRECT):
    # The router reads these at import time, so patch the module values too.
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", redirect_uri)
    monkeypatch.setattr(users_router, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(users_router, "GOOGLE_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(users_router, "GOOGLE_REDIRECT_URI", redirect_uri)
    monkeypatch.setattr(users_router, "FRONTEND_URL", FRONTEND)


@pytest.fixture
def client(monkeypatch, SessionLocal):
    _configure(monkeypatch)
    app = FastAPI()
    app.include_router(users_router.router)

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    return TestClient(app, follow_redirects=False)


def _add_state(SessionLocal, nonce, expires_in=timedelta(minutes=10)):
    db = SessionLocal()
    db.add(OAuthState(nonce_hash=hashlib.sha256(nonce.encode()).hexdigest(),
                      expires_at=datetime.utcnow() + expires_in))
    db.commit()
    db.close()


def _state_count(SessionLocal):
    db = SessionLocal()
    try:
        return db.query(OAuthState).count()
    finally:
        db.close()


def _callback(client, state, cookie=None):
    if cookie is not None:
        client.cookies.set(COOKIE, cookie)
    return client.get("/api/auth/google/callback", params={"code": "c0de", "state": state})


AUTH_FAILED = f"{FRONTEND}/auth/callback?error=auth_failed"


def test_login_stores_nonce_hash_and_sets_matching_cookie(client, SessionLocal):
    r = client.get("/api/auth/google")

    assert r.status_code in (302, 307)
    nonce = r.cookies.get(COOKIE)
    assert nonce
    assert parse_qs(urlparse(r.headers["location"]).query)["state"] == [nonce]
    db = SessionLocal()
    rows = db.query(OAuthState).all()
    db.close()
    assert [row.nonce_hash for row in rows] == [hashlib.sha256(nonce.encode()).hexdigest()]
    set_cookie = r.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie


def test_login_uses_host_prefixed_secure_cookie_on_https(client, monkeypatch):
    _configure(monkeypatch, redirect_uri=HTTPS_REDIRECT)

    r = client.get("/api/auth/google")

    set_cookie = r.headers["set-cookie"]
    assert set_cookie.startswith("__Host-flowdeck-oauth-state=")
    assert "secure" in set_cookie.lower()
    assert "path=/" in set_cookie.lower()


def test_login_without_google_config_returns_500(client, monkeypatch):
    monkeypatch.setattr(users_router, "GOOGLE_CLIENT_ID", "")

    assert client.get("/api/auth/google").status_code == 500


def test_callback_without_cookie_fails_and_skips_exchange(client, SessionLocal, exchange_calls):
    _add_state(SessionLocal, "nonce-1")

    r = _callback(client, "nonce-1")

    assert r.headers["location"] == AUTH_FAILED
    assert exchange_calls == []
    # A failed cookie check must not burn the stored state.
    assert _state_count(SessionLocal) == 1


def test_callback_without_state_param_fails(client, SessionLocal, exchange_calls):
    _add_state(SessionLocal, "nonce-1")
    client.cookies.set(COOKIE, "nonce-1")

    r = client.get("/api/auth/google/callback", params={"code": "c0de"})

    assert r.headers["location"] == AUTH_FAILED
    assert exchange_calls == []


def test_callback_with_mismatched_state_fails_and_skips_exchange(client, SessionLocal, exchange_calls):
    _add_state(SessionLocal, "victim-nonce")
    _add_state(SessionLocal, "attacker-nonce")

    # Attacker's valid state in the URL, victim's cookie in the browser.
    r = _callback(client, "attacker-nonce", cookie="victim-nonce")

    assert r.headers["location"] == AUTH_FAILED
    assert exchange_calls == []


def test_callback_with_https_ignores_unprefixed_cookie(client, SessionLocal, exchange_calls, monkeypatch):
    # On https only the __Host- cookie counts; a plain-named cookie (which a
    # sibling subdomain could plant) must not satisfy the check.
    _configure(monkeypatch, redirect_uri=HTTPS_REDIRECT)
    _add_state(SessionLocal, "nonce-1")

    r = _callback(client, "nonce-1", cookie="nonce-1")

    assert r.headers["location"] == AUTH_FAILED
    assert exchange_calls == []


def test_callback_with_matching_state_puts_token_in_fragment(client, SessionLocal, exchange_calls):
    _add_state(SessionLocal, "nonce-1")

    r = _callback(client, "nonce-1", cookie="nonce-1")

    location = urlparse(r.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == f"{FRONTEND}/auth/callback"
    assert "token" not in location.query
    assert location.query == ""
    fragment = parse_qs(location.fragment)
    assert fragment["token"] == ["jwt-abc.def"]
    assert fragment["email"] == ["g&user@example.com"]
    assert fragment["user_id"] == ["7"]
    assert fragment["is_new"] == ["1"]
    assert exchange_calls == ["c0de"]


def test_callback_success_consumes_state_and_clears_cookie(client, SessionLocal, exchange_calls):
    _add_state(SessionLocal, "nonce-1")

    r = _callback(client, "nonce-1", cookie="nonce-1")

    assert _state_count(SessionLocal) == 0
    set_cookie = r.headers["set-cookie"]
    assert set_cookie.startswith(f"{COOKIE}=")
    assert "max-age=0" in set_cookie.lower()


def test_replayed_state_fails_on_second_use(client, SessionLocal, exchange_calls):
    _add_state(SessionLocal, "nonce-1")
    first = _callback(client, "nonce-1", cookie="nonce-1")
    assert "#" in first.headers["location"]

    second = _callback(client, "nonce-1", cookie="nonce-1")

    assert second.headers["location"] == AUTH_FAILED
    assert exchange_calls == ["c0de"]


def test_expired_state_fails_and_skips_exchange(client, SessionLocal, exchange_calls):
    _add_state(SessionLocal, "nonce-1", expires_in=timedelta(minutes=-1))

    r = _callback(client, "nonce-1", cookie="nonce-1")

    assert r.headers["location"] == AUTH_FAILED
    assert exchange_calls == []


def test_unknown_state_matching_cookie_fails(client, SessionLocal, exchange_calls):
    # Cookie and query agree, but the server never issued this nonce.
    r = _callback(client, "forged", cookie="forged")

    assert r.headers["location"] == AUTH_FAILED
    assert exchange_calls == []


def test_full_login_then_callback_round_trip(client, exchange_calls):
    login = client.get("/api/auth/google")
    nonce = login.cookies.get(COOKIE)

    r = client.get("/api/auth/google/callback", params={"code": "c0de", "state": nonce})

    assert parse_qs(urlparse(r.headers["location"]).fragment)["token"] == ["jwt-abc.def"]
    assert exchange_calls == ["c0de"]
