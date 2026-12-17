"""POST /api/auth/register used to have no limit: a scout made 60 accounts from one
client, each with free tokens and a welcome email to any typed address. These
tests pin the sign-up limit: 3 new accounts per IP per hour -> 429 with
Retry-After, checked before any account is written or email sent, and only
sign-ups that create an account use a slot."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import api_docs
from database import Base, get_db
from models.db_models import User
from routers import users
from services import auth_service

LIMIT = users.REGISTER_RATE_LIMIT_MAX
WINDOW = users.REGISTER_RATE_LIMIT_WINDOW_SECONDS
PASSWORD = "good-password"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(users, "_register_clock", c)
    users.reset_register_rate_limit()
    yield c
    users.reset_register_rate_limit()


@pytest.fixture
def welcome_emails(monkeypatch):
    sent = []
    monkeypatch.setattr(auth_service, "send_welcome_email", lambda email: sent.append(email))
    return sent


@pytest.fixture
def env(clock, welcome_emails, monkeypatch):
    # No default ticker subscriptions: they need the market data gateway.
    monkeypatch.setattr(auth_service, "DEFAULT_SIGNUP_TICKERS", ())
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    def _db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(users.router)
    app.dependency_overrides[get_db] = _db

    def count_users():
        with Session() as s:
            return s.query(User).count()

    yield app, count_users
    engine.dispose()


def _client(app, ip):
    return TestClient(app, client=(ip, 50000))


def _register(client, email, password=PASSWORD):
    return client.post("/api/auth/register", json={"email": email, "password": password})


def test_fourth_signup_from_one_ip_is_refused(env, welcome_emails):
    app, count_users = env
    c = _client(app, "203.0.113.5")
    for i in range(LIMIT):
        assert _register(c, f"user{i}@example.com").status_code == 200
    assert count_users() == LIMIT and len(welcome_emails) == LIMIT

    r = _register(c, "farm@example.com")
    assert r.status_code == 429
    assert r.json()["detail"] == users.REGISTER_RATE_LIMITED_MESSAGE
    assert 1 <= int(r.headers["Retry-After"]) <= WINDOW
    # No account, no welcome email for the refused sign-up.
    assert count_users() == LIMIT
    assert "farm@example.com" not in welcome_emails and len(welcome_emails) == LIMIT


def test_refused_signup_runs_no_register_work(env, monkeypatch):
    app, _ = env
    c = _client(app, "203.0.113.6")
    for i in range(LIMIT):
        assert _register(c, f"u{i}@example.com").status_code == 200
    calls = []
    monkeypatch.setattr(users, "auth_register", lambda *a: calls.append(a))
    assert _register(c, "x@example.com").status_code == 429
    assert calls == []


def test_other_ip_is_not_blocked(env):
    app, count_users = env
    a = _client(app, "203.0.113.7")
    for i in range(LIMIT):
        assert _register(a, f"a{i}@example.com").status_code == 200
    assert _register(a, "a-extra@example.com").status_code == 429
    b = _client(app, "198.51.100.9")
    assert _register(b, "b@example.com").status_code == 200
    assert count_users() == LIMIT + 1


def test_failed_signups_do_not_use_a_slot(env):
    app, count_users = env
    c = _client(app, "203.0.113.8")
    assert _register(c, "first@example.com").status_code == 200
    # Duplicate email (409), short password (400) and bad input (422), many times.
    for _ in range(5):
        assert _register(c, "first@example.com").status_code == 409
        assert _register(c, "short@example.com", password="x").status_code == 400
        assert _register(c, "not-an-email").status_code == 422
    for i in range(LIMIT - 1):
        assert _register(c, f"more{i}@example.com").status_code == 200
    assert count_users() == LIMIT
    assert _register(c, "over@example.com").status_code == 429


def test_signup_works_again_after_the_window(env, clock):
    app, _ = env
    c = _client(app, "203.0.113.9")
    for i in range(LIMIT):
        assert _register(c, f"w{i}@example.com").status_code == 200
    r = _register(c, "early@example.com")
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) == WINDOW

    clock.now += WINDOW - 1
    r = _register(c, "early@example.com")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) == 1

    clock.now += 1
    assert _register(c, "later@example.com").status_code == 200


def test_signup_limit_is_documented():
    text = api_docs.API_DESCRIPTION
    assert f"allows {LIMIT} new accounts per IP address every {WINDOW // 60} minutes" in text
    row = next(l for l in text.splitlines() if l.startswith("| 429"))
    assert users.REGISTER_RATE_LIMITED_MESSAGE in row and "POST /api/auth/register" in row
