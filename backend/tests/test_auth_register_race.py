"""Sign-up races: a double-clicked "Sign up" (or a browser retry) sends two
requests that both pass the "email already registered?" check. The loser must
get the normal 409, not a 500, and leave nothing half-written behind.

The race is forced deterministically: right before the losing request saves,
a second session on the same SQLite file completes the winning sign-up.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base, get_db
from models.db_models import Subscription, User, UserProfile
from services import auth_service
from services.auth_service import (
    DEFAULT_SIGNUP_TICKERS,
    AuthError,
    google_callback,
    register,
)

EMAIL = "race@example.com"


@pytest.fixture
def Session(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/race.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.fixture
def welcome(monkeypatch):
    sent = []
    monkeypatch.setattr(auth_service, "send_welcome_email", lambda e: sent.append(e))
    return sent


@pytest.fixture
def tokens(monkeypatch):
    made = []
    real = auth_service.create_access_token

    def _create(subject):
        made.append(subject)
        return real(subject)

    monkeypatch.setattr(auth_service, "create_access_token", _create)
    return made


def _winner_signs_up_during_hash(monkeypatch, Session):
    """Make hash_password (which runs between the existence check and the
    save) first complete a full sign-up for the same email in another session."""
    real_hash = auth_service.hash_password
    state = {"raced": False}

    def racing_hash(password):
        if not state["raced"]:
            state["raced"] = True
            with Session() as other:
                register(EMAIL, "winner-pass", other)
        return real_hash(password)

    monkeypatch.setattr(auth_service, "hash_password", racing_hash)


def _assert_one_complete_account(Session):
    with Session() as db:
        users = db.query(User).filter(User.email == EMAIL).all()
        assert len(users) == 1
        user_id = users[0].id
        assert db.query(User).count() == 1
        assert db.query(UserProfile).count() == 1
        subs = db.query(Subscription).all()
        assert all(s.user_id == user_id for s in subs)
        assert sorted(s.ticker for s in subs) == sorted(set(DEFAULT_SIGNUP_TICKERS))


def test_losing_register_gets_409_and_leaves_one_account(
    Session, monkeypatch, welcome, tokens
):
    _winner_signs_up_during_hash(monkeypatch, Session)

    with Session() as db:
        with pytest.raises(AuthError) as exc:
            register(EMAIL, "loser-pass", db)
        # The session must be usable again after the rollback.
        assert db.query(User).count() == 1

    assert exc.value.status_code == 409
    assert exc.value.detail == "Email already registered"
    _assert_one_complete_account(Session)
    # Only the winner got a welcome email and a token.
    assert welcome == [EMAIL]
    assert len(tokens) == 1


def test_register_route_returns_409_not_500_after_racing_insert(
    Session, monkeypatch, welcome
):
    from routers.users import router

    _winner_signs_up_during_hash(monkeypatch, Session)

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = _get_db
    client = TestClient(app, raise_server_exceptions=False)

    resp = client.post("/api/auth/register", json={"email": EMAIL, "password": "loser-pass"})

    assert resp.status_code == 409
    assert resp.json()["detail"] == "Email already registered"
    _assert_one_complete_account(Session)
    assert welcome == [EMAIL]


# --- Google first sign-in race ----------------------------------------------


class _FakeResponse:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"id_token": "fake-jwt"}


def _fake_google_modules(id_info: dict) -> dict:
    fake_requests = types.ModuleType("requests")
    fake_requests.post = lambda *args, **kwargs: _FakeResponse()
    fake_google_requests = types.ModuleType("google.auth.transport.requests")
    fake_google_requests.Request = type("_Request", (), {})
    fake_id_token = types.ModuleType("google.oauth2.id_token")
    fake_id_token.verify_oauth2_token = lambda *args, **kwargs: dict(id_info)
    return {
        "requests": fake_requests,
        "google": types.ModuleType("google"),
        "google.auth": types.ModuleType("google.auth"),
        "google.auth.transport": types.ModuleType("google.auth.transport"),
        "google.auth.transport.requests": fake_google_requests,
        "google.oauth2": types.ModuleType("google.oauth2"),
        "google.oauth2.id_token": fake_id_token,
    }


def _race_on_add(db, winner):
    """Before this session adds its new User, let `winner` save one first in
    another session (the lookup in google_callback has already missed)."""
    real_add = db.add
    state = {"raced": False}

    def racing_add(obj, *args, **kwargs):
        if isinstance(obj, User) and not state["raced"]:
            state["raced"] = True
            winner()
        return real_add(obj, *args, **kwargs)

    db.add = racing_add


def _google_login(db, id_info):
    with patch.dict(sys.modules, _fake_google_modules(id_info)):
        return google_callback(
            "oauth-code",
            db,
            client_id="client-id",
            client_secret="client-secret",
            redirect_uri="https://example.com/callback",
        )


def test_google_first_sign_in_race_logs_into_the_winners_account(
    Session, welcome
):
    id_info = {"sub": "google-sub-1", "email": EMAIL, "email_verified": True, "name": "R"}

    def winner():
        with Session() as other:
            _google_login(other, id_info)

    with Session() as db:
        _race_on_add(db, winner)
        user, token, is_new = _google_login(db, id_info)
        assert token
        assert is_new is False
        assert user.email == EMAIL
        assert user.google_id == "google-sub-1"

    _assert_one_complete_account(Session)
    assert welcome == [EMAIL]


def test_google_race_against_password_sign_up_links_the_account(Session, welcome):
    id_info = {"sub": "google-sub-2", "email": EMAIL, "email_verified": True}

    def winner():
        with Session() as other:
            register(EMAIL, "winner-pass", other)

    with Session() as db:
        _race_on_add(db, winner)
        user, token, is_new = _google_login(db, id_info)
        assert token and is_new is False

    with Session() as db:
        assert db.query(User).filter(User.email == EMAIL).one().google_id == "google-sub-2"
    _assert_one_complete_account(Session)


def test_google_id_clash_under_other_email_is_an_auth_error_not_500(Session, welcome):
    # Same Google account, but the winner's row was saved under another email
    # (e.g. the Google address changed). We don't guess which account to use.
    id_info = {"sub": "google-sub-3", "email": EMAIL, "email_verified": True}

    def winner():
        with Session() as other:
            _google_login(other, {**id_info, "email": "old@example.com"})

    with Session() as db:
        _race_on_add(db, winner)
        with pytest.raises(AuthError) as exc:
            _google_login(db, id_info)

    assert exc.value.status_code == 409
    with Session() as db:
        assert db.query(User).count() == 1
        assert db.query(UserProfile).count() == 1
