"""API key endpoints: expires_at handling, and that deactivated, deleted, expired or legacy keys are refused."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
from database import Base, get_db
from models.db_models import ApiKey, User
from routers import api_keys


def _setup(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/keys.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        user = User(email="a@example.com", name="A")
        db.add(user)
        db.commit()
        subject = user.auth_subject

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(api_keys.router)
    app.dependency_overrides[get_db] = _get_db
    token = auth.create_access_token(subject)
    return TestClient(app), {"Authorization": f"Bearer {token}"}, Session


def _create(client, headers, expires_at):
    return client.post(
        "/api/api-keys", json={"name": "bot", "expires_at": expires_at}, headers=headers
    )


def test_naive_expires_at_is_rejected_with_400(tmp_path):
    client, headers, _ = _setup(tmp_path)
    resp = _create(client, headers, "2099-12-31T23:59:59")
    assert resp.status_code == 400
    assert "time zone" in resp.json()["detail"]


def test_offset_expiry_is_stored_as_utc_and_key_works(tmp_path):
    client, headers, Session = _setup(tmp_path)
    eastern = timezone(timedelta(hours=-5))
    target = (datetime.now(timezone.utc) + timedelta(minutes=30)).replace(microsecond=0)
    resp = _create(client, headers, target.astimezone(eastern).isoformat())
    assert resp.status_code == 201

    with Session() as db:
        stored = db.get(ApiKey, resp.json()["id"]).expires_at
    assert stored == target.replace(tzinfo=None)

    use = client.get(
        "/api/api-keys", headers={"Authorization": f"Bearer {resp.json()['key']}"}
    )
    assert use.status_code == 200


def test_past_expires_at_is_rejected(tmp_path):
    client, headers, _ = _setup(tmp_path)
    assert _create(client, headers, "2000-01-01T00:00:00Z").status_code == 400


def test_z_expires_at_is_accepted(tmp_path):
    client, headers, _ = _setup(tmp_path)
    assert _create(client, headers, "2099-12-31T23:59:59Z").status_code == 201


def test_overflowing_expires_at_is_400(tmp_path):
    # Later than now, but past year 9999 once moved to UTC.
    client, headers, _ = _setup(tmp_path)
    resp = _create(client, headers, "9999-12-31T23:59:59-05:00")
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Expiration date is too far in the future"


def test_times_are_sent_as_utc_with_z(tmp_path):
    # Without the "Z" the web page read these as local time, so a Dec 31
    # expiry picked in New York showed as "Expires: 1/1/2027".
    client, headers, _ = _setup(tmp_path)
    resp = _create(client, headers, "2027-01-01T04:59:59Z")
    assert resp.status_code == 201
    body = resp.json()
    assert body["expires_at"] == "2027-01-01T04:59:59Z"
    assert body["created_at"].endswith("Z")

    listed = client.get("/api/api-keys", headers=headers).json()
    assert listed[0]["expires_at"] == "2027-01-01T04:59:59Z"
    assert listed[0]["created_at"].endswith("Z")
    assert listed[0]["last_used_at"] is None

    assert client.get("/api/api-keys", headers=_bearer(body["key"])).status_code == 200
    used = client.get("/api/api-keys", headers=headers).json()[0]
    assert used["last_used_at"].endswith("Z")
    datetime.fromisoformat(used["last_used_at"].replace("Z", "+00:00"))


def _bearer(key):
    return {"Authorization": f"Bearer {key}"}


def _new_key(client, headers):
    resp = _create(client, headers, None)
    assert resp.status_code == 201
    return resp.json()["id"], resp.json()["key"]


def _other_users_key(Session):
    """A key owned by a second user, made directly so the caller never holds it."""
    from services import api_key_service

    with Session() as db:
        other = User(email="b@example.com", name="B")
        db.add(other)
        db.commit()
        api_key, full_key = api_key_service.create(db, other.id, "theirs")
        return api_key.id, full_key


def test_deactivated_key_is_refused(tmp_path):
    client, headers, _ = _setup(tmp_path)
    key_id, key = _new_key(client, headers)
    resp = client.patch(f"/api/api-keys/{key_id}/deactivate", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["is_active"] is False
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 401


def test_reactivated_key_works_again(tmp_path):
    client, headers, _ = _setup(tmp_path)
    key_id, key = _new_key(client, headers)
    client.patch(f"/api/api-keys/{key_id}/deactivate", headers=headers)
    resp = client.patch(f"/api/api-keys/{key_id}/activate", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["is_active"] is True
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 200


def test_deleted_key_is_refused(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, key = _new_key(client, headers)
    assert client.delete(f"/api/api-keys/{key_id}", headers=headers).status_code == 204
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 401
    with Session() as db:
        assert db.get(ApiKey, key_id) is None


def test_delete_missing_key_is_404(tmp_path):
    client, headers, _ = _setup(tmp_path)
    assert client.delete("/api/api-keys/9999", headers=headers).status_code == 404


def test_deleting_twice_is_404_the_second_time(tmp_path):
    client, headers, _ = _setup(tmp_path)
    key_id, _ = _new_key(client, headers)
    assert client.delete(f"/api/api-keys/{key_id}", headers=headers).status_code == 204
    assert client.delete(f"/api/api-keys/{key_id}", headers=headers).status_code == 404


def test_cannot_delete_another_users_key(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, their_key = _other_users_key(Session)
    resp = client.delete(f"/api/api-keys/{key_id}", headers=headers)
    assert resp.status_code == 404
    assert client.get("/api/api-keys", headers=_bearer(their_key)).status_code == 200


def test_cannot_deactivate_another_users_key(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, their_key = _other_users_key(Session)
    resp = client.patch(f"/api/api-keys/{key_id}/deactivate", headers=headers)
    assert resp.status_code == 404
    assert client.get("/api/api-keys", headers=_bearer(their_key)).status_code == 200


def test_cannot_activate_another_users_key(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, _ = _other_users_key(Session)
    with Session() as db:
        db.get(ApiKey, key_id).is_active = False
        db.commit()
    resp = client.patch(f"/api/api-keys/{key_id}/activate", headers=headers)
    assert resp.status_code == 404
    with Session() as db:
        assert db.get(ApiKey, key_id).is_active is False


def test_other_users_keys_are_not_listed(tmp_path):
    client, headers, Session = _setup(tmp_path)
    _other_users_key(Session)
    resp = client.get("/api/api-keys", headers=headers)
    assert resp.status_code == 200
    assert resp.json() == []


def test_expired_key_is_refused(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, key = _new_key(client, headers)
    with Session() as db:
        naive_utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.get(ApiKey, key_id).expires_at = naive_utc_now - timedelta(minutes=1)
        db.commit()
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 401


def test_key_whose_owner_subject_changed_is_refused(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, key = _new_key(client, headers)
    with Session() as db:
        db.get(ApiKey, key_id).user_subject = "someone-else"
        db.commit()
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 401


def test_legacy_key_without_subject_is_refused(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, key = _new_key(client, headers)
    with Session() as db:
        db.get(ApiKey, key_id).user_subject = None
        db.commit()
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 401


def test_legacy_key_cannot_be_reactivated(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, _ = _new_key(client, headers)
    with Session() as db:
        row = db.get(ApiKey, key_id)
        row.user_subject = None
        row.is_active = False
        db.commit()
    resp = client.patch(f"/api/api-keys/{key_id}/activate", headers=headers)
    assert resp.status_code == 404
    assert "Legacy key was revoked" in resp.json()["detail"]
    with Session() as db:
        assert db.get(ApiKey, key_id).is_active is False


def test_unknown_api_key_is_refused(tmp_path):
    client, _, _ = _setup(tmp_path)
    assert client.get("/api/api-keys", headers=_bearer("fd_live_nope")).status_code == 401


# --- API keys cannot manage keys or the account (only a login session can) ---
#
# A leaked key used to be able to mint a fresh key, so revoking the leaked one
# did not cut the holder off, and could wipe a Google-only account, which has
# no password to re-check.


def _account_app(Session):
    from routers import admin, me, users

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    for r in (api_keys.router, users.router, me.router, admin.router):
        app.include_router(r)
    app.dependency_overrides[get_db] = _get_db
    return TestClient(app)


def _key_count(Session):
    with Session() as db:
        return db.query(ApiKey).count()


def test_api_key_cannot_create_another_key(tmp_path):
    client, headers, Session = _setup(tmp_path)
    _, key_a = _new_key(client, headers)
    resp = client.post("/api/api-keys", json={"name": "b"}, headers=_bearer(key_a))
    assert resp.status_code == 403
    assert "signed-in session" in resp.json()["detail"]
    assert "key" not in resp.json()
    assert _key_count(Session) == 1


def test_api_key_cannot_activate_a_key(tmp_path):
    client, headers, Session = _setup(tmp_path)
    _, key_a = _new_key(client, headers)
    b_id, _ = _new_key(client, headers)
    assert client.patch(f"/api/api-keys/{b_id}/deactivate", headers=headers).status_code == 200
    resp = client.patch(f"/api/api-keys/{b_id}/activate", headers=_bearer(key_a))
    assert resp.status_code == 403
    with Session() as db:
        assert db.get(ApiKey, b_id).is_active is False


def test_api_key_cannot_delete_a_key(tmp_path):
    client, headers, Session = _setup(tmp_path)
    _, key_a = _new_key(client, headers)
    b_id, _ = _new_key(client, headers)
    assert client.delete(f"/api/api-keys/{b_id}", headers=_bearer(key_a)).status_code == 403
    with Session() as db:
        assert db.get(ApiKey, b_id) is not None


def test_api_key_can_still_deactivate_itself(tmp_path):
    client, headers, _ = _setup(tmp_path)
    a_id, key_a = _new_key(client, headers)
    resp = client.patch(f"/api/api-keys/{a_id}/deactivate", headers=_bearer(key_a))
    assert resp.status_code == 200
    assert client.get("/api/api-keys", headers=_bearer(key_a)).status_code == 401


def test_api_key_cannot_delete_passwordless_account(tmp_path):
    client, headers, Session = _setup(tmp_path)
    _, key_a = _new_key(client, headers)
    with Session() as db:
        user = db.query(User).one()
        assert user.hashed_password is None
        user_id = user.id
    account = _account_app(Session)
    resp = account.request("DELETE", "/api/auth/account", json={}, headers=_bearer(key_a))
    assert resp.status_code == 403
    with Session() as db:
        assert db.get(User, user_id) is not None


def test_api_key_cannot_change_profile_or_password(tmp_path):
    client, headers, Session = _setup(tmp_path)
    _, key_a = _new_key(client, headers)
    account = _account_app(Session)
    resp = account.patch("/api/me", json={"name": "Mallory"}, headers=_bearer(key_a))
    assert resp.status_code == 403
    with Session() as db:
        assert db.query(User).one().name == "A"


def test_admin_api_key_cannot_grant_tokens_or_delete_users(tmp_path):
    client, headers, Session = _setup(tmp_path)
    _, key_a = _new_key(client, headers)
    with Session() as db:
        db.query(User).one().is_admin = True
        other = User(email="b@example.com", name="B")
        db.add(other)
        db.commit()
        other_id = other.id
    account = _account_app(Session)
    grant = account.post(
        f"/api/admin/users/{other_id}/tokens",
        json={"amount": 500, "request_id": "00000000-0000-4000-8000-000000000001", "reason": "test grant"},
        headers=_bearer(key_a),
    )
    assert grant.status_code == 403
    assert account.delete(f"/api/admin/users/{other_id}", headers=_bearer(key_a)).status_code == 403
    assert account.post("/api/tokens/top-up", json={"amount": 5}, headers=_bearer(key_a)).status_code == 403
    with Session() as db:
        assert db.get(User, other_id) is not None


def test_login_session_can_still_manage_keys_and_delete_account(tmp_path):
    client, headers, Session = _setup(tmp_path)
    assert client.post("/api/api-keys", json={"name": "a"}, headers=headers).status_code == 201
    b_id, _ = _new_key(client, headers)
    client.patch(f"/api/api-keys/{b_id}/deactivate", headers=headers)
    assert client.patch(f"/api/api-keys/{b_id}/activate", headers=headers).status_code == 200
    assert client.delete(f"/api/api-keys/{b_id}", headers=headers).status_code == 204
    account = _account_app(Session)
    assert account.patch("/api/me", json={"name": "New"}, headers=headers).status_code == 200
    resp = account.request("DELETE", "/api/auth/account", json={}, headers=headers)
    assert resp.status_code == 204
    with Session() as db:
        assert db.query(User).count() == 0


# --- last_used_at is bookkeeping: it must never fail the request ---
#
# Every API-key request used to commit last_used_at, so it took SQLite's write
# lock and answered 500 when an analysis or brief held the lock past
# busy_timeout.


def _last_used(Session, key_id):
    with Session() as db:
        return db.get(ApiKey, key_id).last_used_at


def test_api_key_still_authenticates_when_last_used_save_fails(tmp_path, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session as OrmSession

    client, headers, Session = _setup(tmp_path)
    key_id, key = _new_key(client, headers)

    real_commit = OrmSession.commit
    calls = {"n": 0}

    def flaky_commit(self):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("UPDATE api_keys", {}, Exception("database is locked"))
        return real_commit(self)

    monkeypatch.setattr(OrmSession, "commit", flaky_commit)
    resp = client.get("/api/api-keys", headers=_bearer(key))
    assert resp.status_code == 200
    assert [k["id"] for k in resp.json()] == [key_id]
    assert calls["n"] == 1
    assert _last_used(Session, key_id) is None

    # The rolled-back save left nothing broken: the next request saves fine.
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 200
    assert _last_used(Session, key_id) is not None


def test_last_used_at_is_written_at_most_once_a_minute(tmp_path):
    client, headers, Session = _setup(tmp_path)
    key_id, key = _new_key(client, headers)

    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 200
    first = _last_used(Session, key_id)
    assert first is not None
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 200
    assert _last_used(Session, key_id) == first

    stale = first - timedelta(seconds=61)
    with Session() as db:
        db.get(ApiKey, key_id).last_used_at = stale
        db.commit()
    assert client.get("/api/api-keys", headers=_bearer(key)).status_code == 200
    assert _last_used(Session, key_id) > stale
