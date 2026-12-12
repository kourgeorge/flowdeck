"""A password change signs out login tokens made before it.

Before this, update_profile only swapped the hash and tokens carried just
sub + exp, so a stolen token kept full access for its 7 days after the owner
changed the password. API keys are separate (they have their own revoke).
"""
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import jwt as pyjwt
from fastapi import FastAPI
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.websockets import WebSocketDisconnect
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
from database import Base, get_db
from models.db_models import ApiKey, User
from routers import analyses, me
from services import me_service

OLD_PASSWORD = "old-password-1"
NEW_PASSWORD = "new-password-2"


def _old_token(subject, *, with_iat=True, age_seconds=60):
    """A login token issued a minute ago (well outside the 1 s slack)."""
    now = int(time.time())
    claims = {"sub": subject, "exp": now + 3600}
    if with_iat:
        claims["iat"] = now - age_seconds
    return pyjwt.encode(claims, auth.JWT_SECRET, algorithm=auth.JWT_ALGORITHM)


def _setup(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path}/sessions.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        user = User(email="a@example.com", name="A", hashed_password=auth.hash_password(OLD_PASSWORD))
        db.add(user)
        db.commit()
        subject, user_id = user.auth_subject, user.id

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(me.router)
    app.dependency_overrides[get_db] = _get_db

    monkeypatch.setattr(analyses, "active_connections", {})
    monkeypatch.setattr(analyses, "_send_locks", {})
    monkeypatch.setattr(analyses, "_main_loop", None)
    monkeypatch.setattr(analyses, "SessionLocal", Session)

    class _NoStatus:
        def get_analysis_status(self, _run_id):
            return None

    monkeypatch.setattr(analyses.app_services, "get_analysis_service", lambda: _NoStatus())
    app.include_router(analyses.ws_router)
    return TestClient(app), Session, subject, user_id


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _ws_accepts(client, token):
    try:
        with client.websocket_connect(f"/ws/analyses/7?token={token}") as ws:
            ws.send_text("ping")
            return ws.receive_text() is not None
    except WebSocketDisconnect as exc:
        assert exc.code == 4001
        return False


def _change_password(client, token):
    return client.patch(
        "/api/me",
        json={"current_password": OLD_PASSWORD, "new_password": NEW_PASSWORD},
        headers=_bearer(token),
    )


def test_token_from_before_password_change_is_refused(tmp_path, monkeypatch):
    client, _, subject, _ = _setup(tmp_path, monkeypatch)
    stolen = _old_token(subject)
    assert client.get("/api/me", headers=_bearer(stolen)).status_code == 200
    assert _ws_accepts(client, stolen)

    resp = _change_password(client, stolen)
    assert resp.status_code == 200

    assert client.get("/api/me", headers=_bearer(stolen)).status_code == 401
    assert not _ws_accepts(client, stolen)


def test_old_token_without_iat_is_refused_after_password_change(tmp_path, monkeypatch):
    client, _, subject, _ = _setup(tmp_path, monkeypatch)
    legacy = _old_token(subject, with_iat=False)
    assert _change_password(client, legacy).status_code == 200
    assert client.get("/api/me", headers=_bearer(legacy)).status_code == 401
    assert not _ws_accepts(client, legacy)


@pytest.mark.parametrize("bad_iat", ["9999999999", True, None, [1]])
def test_odd_iat_values_are_refused_after_password_change(tmp_path, monkeypatch, bad_iat):
    client, Session, subject, user_id = _setup(tmp_path, monkeypatch)
    with Session() as db:
        db.get(User, user_id).password_changed_at = datetime.utcnow() - timedelta(minutes=5)
        db.commit()
    claims = {"sub": subject, "exp": int(time.time()) + 3600, "iat": bad_iat}
    # PyJWT itself rejects some non-numeric iat values; either way it must not get in.
    token = pyjwt.encode(claims, auth.JWT_SECRET, algorithm=auth.JWT_ALGORITHM)
    assert client.get("/api/me", headers=_bearer(token)).status_code == 401


def test_fresh_token_from_patch_me_works(tmp_path, monkeypatch):
    client, _, subject, _ = _setup(tmp_path, monkeypatch)
    resp = _change_password(client, _old_token(subject))
    fresh = resp.json()["access_token"]
    assert fresh
    me_resp = client.get("/api/me", headers=_bearer(fresh))
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "a@example.com"
    assert _ws_accepts(client, fresh)
    # A token made right after the change (same second) also works.
    assert client.get("/api/me", headers=_bearer(auth.create_access_token(subject))).status_code == 200


def test_user_who_never_changed_password_keeps_all_tokens(tmp_path, monkeypatch):
    client, _, subject, _ = _setup(tmp_path, monkeypatch)
    for token in (
        _old_token(subject, age_seconds=6 * 24 * 3600),
        _old_token(subject, with_iat=False),
        auth.create_access_token(subject),
    ):
        assert client.get("/api/me", headers=_bearer(token)).status_code == 200
        assert _ws_accepts(client, token)


def test_name_only_change_logs_nobody_out(tmp_path, monkeypatch):
    client, Session, subject, user_id = _setup(tmp_path, monkeypatch)
    token = _old_token(subject)
    resp = client.patch("/api/me", json={"name": "New Name"}, headers=_bearer(token))
    assert resp.status_code == 200
    assert resp.json()["access_token"] is None
    with Session() as db:
        assert db.get(User, user_id).password_changed_at is None
    assert client.get("/api/me", headers=_bearer(token)).status_code == 200


def test_wrong_current_password_does_not_sign_out(tmp_path, monkeypatch):
    client, _, subject, _ = _setup(tmp_path, monkeypatch)
    token = _old_token(subject)
    resp = client.patch(
        "/api/me",
        json={"current_password": "wrong-password", "new_password": NEW_PASSWORD},
        headers=_bearer(token),
    )
    assert resp.status_code == 400
    assert "access_token" not in resp.json()
    assert client.get("/api/me", headers=_bearer(token)).status_code == 200


def test_api_keys_keep_working_after_password_change(tmp_path, monkeypatch):
    client, Session, subject, user_id = _setup(tmp_path, monkeypatch)
    raw_key, key_hash = ApiKey.generate_key()
    with Session() as db:
        db.add(ApiKey(user_id=user_id, user_subject=subject, key_hash=key_hash,
                      key_prefix=raw_key[:16], name="bot"))
        db.commit()
    assert _change_password(client, _old_token(subject)).status_code == 200
    assert client.get("/api/me", headers=_bearer(raw_key)).status_code == 200
    with Session() as db:
        user = auth.get_current_user_optional(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=raw_key), db
        )
        assert user is not None and user.id == user_id


def test_update_profile_sets_password_changed_at(tmp_path, monkeypatch):
    _, Session, _, user_id = _setup(tmp_path, monkeypatch)
    before = datetime.utcnow()
    with Session() as db:
        user = me_service.update_profile(
            db, user_id, current_password=OLD_PASSWORD, new_password=NEW_PASSWORD
        )
        assert user.password_changed_at is not None
        assert before - timedelta(seconds=1) <= user.password_changed_at <= datetime.utcnow()


def test_create_access_token_includes_iat():
    claims = auth.decode_token_claims(auth.create_access_token("user-1"))
    assert abs(claims["iat"] - time.time()) < 5


def test_migration_adds_password_changed_at_to_existing_db(tmp_path):
    from schema_migrations import migrate

    engine = create_engine(f"sqlite:///{tmp_path / 'v1.sqlite'}")
    Base.metadata.create_all(engine)
    with engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE users DROP COLUMN password_changed_at")
        c.exec_driver_sql("CREATE TABLE schema_versions (version INTEGER PRIMARY KEY)")
        c.exec_driver_sql("INSERT INTO schema_versions VALUES (1)")
        c.exec_driver_sql("INSERT INTO users (id, auth_subject, email, token_balance, is_admin, created_at, updated_at) "
                          "VALUES (1, 'subject-subject-subject-subject-1', 'x@example.invalid', 0, 0, '2026-01-01', '2026-01-01')")
    migrate(engine)
    migrate(engine)
    with engine.connect() as c:
        assert c.exec_driver_sql("SELECT password_changed_at FROM users").fetchall() == [(None,)]
        assert c.exec_driver_sql("SELECT version FROM schema_versions ORDER BY version").fetchall() == [(1,), (2,)]
    engine.dispose()
