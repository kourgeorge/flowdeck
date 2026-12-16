"""POST /api/auth/login used to take unlimited wrong passwords: a scout sent 200
in a row (all 401) and the right one still worked. These tests pin the failed
login limit: 10 per email or 30 per IP in 15 minutes -> 429 with Retry-After,
checked before bcrypt runs, and the same answer for unknown emails."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from auth import hash_password
from database import Base, get_db
from models.db_models import User
from routers import users
from services import auth_service, login_limiter

EMAIL = "victim@example.com"
PASSWORD = "right-password"
WINDOW = login_limiter.WINDOW_SECONDS


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(login_limiter, "_clock", c)
    login_limiter.reset()
    yield c
    login_limiter.reset()


@pytest.fixture
def bcrypt_calls(monkeypatch):
    calls = []
    real = auth_service.verify_password

    def counting(password, hashed):
        calls.append(password)
        return real(password, hashed)

    monkeypatch.setattr(auth_service, "verify_password", counting)
    return calls


@pytest.fixture
def app(clock):
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    with Session() as s:
        s.add(User(email=EMAIL, hashed_password=hash_password(PASSWORD), token_balance=0))
        s.commit()

    def _db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(users.router)
    app.dependency_overrides[get_db] = _db
    yield app
    engine.dispose()


def _client(app, ip="10.0.0.1"):
    return TestClient(app, client=(ip, 50000))


def _login(client, email=EMAIL, password="wrong-pass"):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def test_eleventh_wrong_try_gets_429_without_bcrypt(app, clock, bcrypt_calls):
    c = _client(app)
    for _ in range(10):
        assert _login(c).status_code == 401
        clock.now += 1
    assert len(bcrypt_calls) == 10

    resp = _login(c)
    assert resp.status_code == 429
    # Oldest failure was at 1000, now is 1010: it leaves the window in WINDOW - 10 s.
    assert resp.headers["Retry-After"] == str(WINDOW - 10)
    assert len(bcrypt_calls) == 10


def test_right_password_refused_during_lock_then_works_after_window(app, clock, bcrypt_calls):
    c = _client(app)
    for _ in range(10):
        assert _login(c).status_code == 401
    assert _login(c, password=PASSWORD).status_code == 429
    assert len(bcrypt_calls) == 10

    # Email case and spaces don't give a fresh counter.
    assert _login(c, email="  VICTIM@Example.com", password=PASSWORD).status_code == 429

    clock.now += WINDOW + 1
    resp = _login(c, password=PASSWORD)
    assert resp.status_code == 200
    assert resp.json()["email"] == EMAIL


def test_success_resets_email_count(app, clock):
    c = _client(app)
    for _ in range(9):
        assert _login(c).status_code == 401
    assert _login(c, password=PASSWORD).status_code == 200
    for _ in range(10):
        assert _login(c).status_code == 401
    assert _login(c).status_code == 429


def test_ip_limit_across_many_emails(app, clock):
    c = _client(app)
    for i in range(30):
        assert _login(c, email=f"user{i}@example.com").status_code == 401
    resp = _login(c, email="someone-new@example.com")
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) == WINDOW
    # The real owner from another address is not locked out by this IP.
    assert _login(_client(app, ip="10.0.0.2"), password=PASSWORD).status_code == 200


def test_unknown_email_looks_the_same_as_known(app, clock):
    c = _client(app)
    ghost = "nobody@example.com"
    known, unknown = [], []
    for _ in range(11):
        known.append(_login(c))
        unknown.append(_login(_client(app, ip="10.0.0.9"), email=ghost))
    assert [r.status_code for r in known] == [r.status_code for r in unknown] == [401] * 10 + [429]
    assert known[0].json() == unknown[0].json()
    assert known[-1].json() == unknown[-1].json()
    assert known[-1].headers["Retry-After"] == unknown[-1].headers["Retry-After"]


def _slow_wrong_login(calls, lock, delay=0.2):
    import time

    def fake(email, password, db):
        with lock:
            calls.append(email)
        time.sleep(delay)
        raise auth_service.AuthError(401, "Invalid email or password")

    return fake


def test_parallel_wrong_passwords_cannot_pass_the_email_limit(app, clock, monkeypatch):
    # T-479: the check and the count used to take the lock separately, so 40
    # parallel wrong passwords (one per worker thread) all saw "not locked"
    # and all ran bcrypt. The try is now counted before the password check.
    import threading

    calls, calls_lock = [], threading.Lock()
    monkeypatch.setattr(users, "auth_login", _slow_wrong_login(calls, calls_lock))
    c = _client(app)
    start = threading.Barrier(40)
    codes, codes_lock = [], threading.Lock()

    def worker():
        start.wait()
        code = _login(c).status_code
        with codes_lock:
            codes.append(code)

    threads = [threading.Thread(target=worker) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(calls) <= login_limiter.MAX_FAILURES_PER_EMAIL
    assert codes.count(401) == len(calls)
    assert codes.count(429) == 40 - len(calls)
    # Afterwards the email stays locked, even for the right password.
    assert _login(c, password=PASSWORD).status_code == 429


def test_server_error_gives_the_slot_back(app, clock, monkeypatch):
    real = users.auth_login

    def broken(email, password, db):
        raise RuntimeError("database went away")

    monkeypatch.setattr(users, "auth_login", broken)
    c = TestClient(app, client=("10.0.0.1", 50000), raise_server_exceptions=False)
    for _ in range(15):
        assert _login(c).status_code == 500
    assert login_limiter._by_email.count(EMAIL) == 0
    assert login_limiter._by_ip.count("10.0.0.1") == 0

    monkeypatch.setattr(users, "auth_login", real)
    # All 10 wrong tries are still available.
    for _ in range(10):
        assert _login(c).status_code == 401
    assert _login(c).status_code == 429


def test_non_401_auth_error_gives_the_slot_back(app, clock, monkeypatch):
    def oauth_only(email, password, db):
        raise auth_service.AuthError(400, "Use Google sign-in for this account")

    monkeypatch.setattr(users, "auth_login", oauth_only)
    c = _client(app)
    for _ in range(15):
        assert _login(c).status_code == 400
    assert login_limiter._by_email.count(EMAIL) == 0
    assert login_limiter._by_ip.count("10.0.0.1") == 0


def test_successful_logins_do_not_use_up_the_ip_limit(app, clock):
    # Only wrong passwords count against an address, so an office behind one
    # NAT address can keep signing in.
    c = _client(app)
    for _ in range(login_limiter.MAX_FAILURES_PER_IP + 5):
        assert _login(c, password=PASSWORD).status_code == 200
    assert login_limiter._by_ip.count("10.0.0.1") == 0


def test_try_begin_counts_in_both_windows_at_once(clock):
    for _ in range(login_limiter.MAX_FAILURES_PER_EMAIL):
        assert login_limiter.try_begin("A@x.com ", "1.2.3.4") is None
    assert login_limiter._by_email.count("a@x.com") == 10
    assert login_limiter._by_ip.count("1.2.3.4") == 10
    wait = login_limiter.try_begin("a@x.com", "1.2.3.4")
    assert wait == WINDOW
    # A refused try is not counted.
    assert login_limiter._by_ip.count("1.2.3.4") == 10
