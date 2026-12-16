"""Subscriptions router: duplicate subscribes, ticker validation, and unknown-ticker PATCH/DELETE."""
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
from database import Base, get_db
from models.db_models import Subscription, User
from routers import subscriptions


def _setup(tmp_path, monkeypatch, wrap_session=None):
    engine = create_engine(
        f"sqlite:///{tmp_path}/subs.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        user = User(email="a@example.com", name="A")
        db.add(user)
        db.commit()
        subject, user_id = user.auth_subject, user.id

    def _get_db():
        db = Session()
        if wrap_session:
            wrap_session(db)
        try:
            yield db
        finally:
            db.close()

    sent = {"admin": [], "confirm": []}
    monkeypatch.setattr(
        subscriptions,
        "notify_admin_new_subscription",
        lambda user_email, ticker: sent["admin"].append(ticker),
    )
    monkeypatch.setattr(
        subscriptions,
        "send_subscription_confirmation",
        lambda user_email, ticker: sent["confirm"].append(ticker),
    )

    app = FastAPI()
    app.include_router(subscriptions.router)
    app.dependency_overrides[get_db] = _get_db
    token = auth.create_access_token(subject)
    return TestClient(app), {"Authorization": f"Bearer {token}"}, Session, user_id, sent


def test_double_subscribe_returns_201_once_row_and_emails_once(tmp_path, monkeypatch):
    client, headers, Session, _, sent = _setup(tmp_path, monkeypatch)
    first = client.post("/api/subscriptions", json={"ticker": " aapl "}, headers=headers)
    second = client.post("/api/subscriptions", json={"ticker": " aapl "}, headers=headers)

    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["ticker"] == "AAPL" and second.json()["ticker"] == "AAPL"
    assert first.json()["id"] == second.json()["id"]
    with Session() as db:
        assert db.query(Subscription).count() == 1
    assert sent == {"admin": ["AAPL"], "confirm": ["AAPL"]}


def test_racing_insert_returns_existing_subscription(tmp_path, monkeypatch):
    # Simulate a second tab winning the race: after this request's existence
    # check but before it takes the user lock, another session inserts the same
    # (user, ticker), so the unique constraint makes this commit raise
    # IntegrityError. (Once the lock is held no other insert can land first.)
    holder = {}

    def wrap(db):
        real_execute = db.execute
        state = {"done": False}

        def racing_execute(statement, *args, **kwargs):
            if not state["done"] and "UPDATE users" in str(statement):
                state["done"] = True
                with holder["Session"]() as other:
                    other.add(Subscription(user_id=holder["user_id"], ticker="MSFT"))
                    other.commit()
            return real_execute(statement, *args, **kwargs)

        db.execute = racing_execute

    client, headers, Session, user_id, sent = _setup(tmp_path, monkeypatch, wrap)
    holder.update(Session=Session, user_id=user_id)

    resp = client.post("/api/subscriptions", json={"ticker": "msft"}, headers=headers)

    assert resp.status_code == 201
    with Session() as db:
        rows = db.query(Subscription).all()
    assert len(rows) == 1
    assert resp.json()["id"] == rows[0].id
    assert resp.json()["ticker"] == "MSFT"
    assert sent == {"admin": [], "confirm": []}


def test_invalid_tickers_are_rejected_with_400(tmp_path, monkeypatch):
    client, headers, Session, _, sent = _setup(tmp_path, monkeypatch)
    for bad in ("A" * 200, "$$$; DROP"):
        resp = client.post("/api/subscriptions", json={"ticker": bad}, headers=headers)
        assert resp.status_code == 400, bad
    with Session() as db:
        assert db.query(Subscription).count() == 0
    assert sent == {"admin": [], "confirm": []}


def test_patch_unknown_is_404_and_delete_unknown_is_204(tmp_path, monkeypatch):
    client, headers, *_ = _setup(tmp_path, monkeypatch)
    patch = client.patch(
        "/api/subscriptions/NOPE", json={"email_updates": False}, headers=headers
    )
    assert patch.status_code == 404
    delete = client.delete("/api/subscriptions/NOPE", headers=headers)
    assert delete.status_code == 204


LIMIT_MESSAGE = "You can follow up to 20 stocks. Remove one to add another."


def _seed(Session, user_id, count, prefix="T"):
    with Session() as db:
        for i in range(count):
            db.add(Subscription(user_id=user_id, ticker=f"{prefix}{i}"))
        db.commit()


def _count(Session, user_id):
    with Session() as db:
        return db.query(Subscription).filter(Subscription.user_id == user_id).count()


def test_21st_ticker_is_409_with_message_and_no_row(tmp_path, monkeypatch):
    client, headers, Session, user_id, sent = _setup(tmp_path, monkeypatch)
    for i in range(20):
        resp = client.post("/api/subscriptions", json={"ticker": f"T{i}"}, headers=headers)
        assert resp.status_code == 201, i

    resp = client.post("/api/subscriptions", json={"ticker": "NVDA"}, headers=headers)

    assert resp.status_code == 409
    assert resp.json()["detail"] == LIMIT_MESSAGE
    assert _count(Session, user_id) == 20
    with Session() as db:
        assert db.query(Subscription).filter(Subscription.ticker == "NVDA").count() == 0
    assert "NVDA" not in sent["admin"] and "NVDA" not in sent["confirm"]


def test_resubscribe_existing_ticker_at_limit_still_succeeds(tmp_path, monkeypatch):
    client, headers, Session, user_id, _ = _setup(tmp_path, monkeypatch)
    _seed(Session, user_id, 20)

    resp = client.post("/api/subscriptions", json={"ticker": "t5"}, headers=headers)

    assert resp.status_code == 201
    assert resp.json()["ticker"] == "T5"
    assert _count(Session, user_id) == 20


def test_user_already_over_limit_keeps_rows_cannot_add_but_can_unsubscribe(tmp_path, monkeypatch):
    client, headers, Session, user_id, _ = _setup(tmp_path, monkeypatch)
    _seed(Session, user_id, 25)

    resp = client.post("/api/subscriptions", json={"ticker": "NEW"}, headers=headers)
    assert resp.status_code == 409
    assert resp.json()["detail"] == LIMIT_MESSAGE
    assert _count(Session, user_id) == 25

    assert client.delete("/api/subscriptions/T0", headers=headers).status_code == 204
    assert _count(Session, user_id) == 24
    # Still above the limit after one removal, so adding stays blocked.
    assert client.post("/api/subscriptions", json={"ticker": "NEW"}, headers=headers).status_code == 409


def test_limit_is_per_user(tmp_path, monkeypatch):
    client, headers, Session, user_id, _ = _setup(tmp_path, monkeypatch)
    _seed(Session, user_id, 20)
    with Session() as db:
        other = User(email="b@example.com", name="B")
        db.add(other)
        db.commit()
        other_subject, other_id = other.auth_subject, other.id
    _seed(Session, other_id, 19, prefix="O")
    other_headers = {"Authorization": f"Bearer {auth.create_access_token(other_subject)}"}

    assert client.post("/api/subscriptions", json={"ticker": "NVDA"}, headers=headers).status_code == 409
    resp = client.post("/api/subscriptions", json={"ticker": "NVDA"}, headers=other_headers)
    assert resp.status_code == 201
    assert _count(Session, other_id) == 20
    assert _count(Session, user_id) == 20


def test_subscribe_many_refuses_a_batch_past_the_limit(tmp_path, monkeypatch):
    import pytest
    from services import subscription_service

    _, _, Session, user_id, _ = _setup(tmp_path, monkeypatch)
    _seed(Session, user_id, 18)
    with Session() as db:
        with pytest.raises(subscription_service.SubscriptionLimitError):
            subscription_service.subscribe_many(db, user_id, ["A1", "A2", "A3"])
        # Tickers already followed do not count toward the batch.
        added = subscription_service.subscribe_many(db, user_id, ["T0", "A1", "A2"])
        db.commit()
        assert {s.ticker for s in added} == {"A1", "A2"}
    assert _count(Session, user_id) == 20


def _run_in_parallel(workers):
    # A barrier makes all threads hit the count check together, which is how
    # parallel POST /api/subscriptions requests on the thread pool slipped past it.
    import threading

    barrier = threading.Barrier(len(workers))
    results = [None] * len(workers)

    def run(i, work):
        barrier.wait()
        try:
            results[i] = work()
        except Exception as exc:  # noqa: BLE001 - the test inspects what came back
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i, w)) for i, w in enumerate(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_parallel_subscribes_cannot_pass_the_limit(tmp_path, monkeypatch):
    from services import subscription_service

    _, _, Session, user_id, _ = _setup(tmp_path, monkeypatch)
    _seed(Session, user_id, 18)

    def worker(ticker):
        def work():
            with Session() as db:
                _, created = subscription_service.subscribe(db, user_id, ticker)
                return created
        return work

    results = _run_in_parallel([worker(f"P{i}") for i in range(10)])

    assert results.count(True) == 2, results
    assert sum(isinstance(r, subscription_service.SubscriptionLimitError) for r in results) == 8, results
    assert _count(Session, user_id) == 20


def test_parallel_subscribe_many_batches_cannot_pass_the_limit(tmp_path, monkeypatch):
    from services import subscription_service

    _, _, Session, user_id, _ = _setup(tmp_path, monkeypatch)
    _seed(Session, user_id, 18)

    def worker(i):
        def work():
            with Session() as db:
                added = subscription_service.subscribe_many(db, user_id, [f"B{i}"])
                db.commit()
                return len(added)
        return work

    results = _run_in_parallel([worker(i) for i in range(10)])

    assert results.count(1) == 2, results
    assert sum(isinstance(r, subscription_service.SubscriptionLimitError) for r in results) == 8, results
    assert _count(Session, user_id) == 20
