"""GET /api/tokens/usage-history: refunded analyses and digests are not counted as spent."""
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
from database import Base, get_db
from models.db_models import Execution, User
from routers import tokens
from services import token_service


def _client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/usage.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(tokens.router)
    app.dependency_overrides[get_db] = _get_db
    return Session, TestClient(app)


def _headers(subject):
    return {"Authorization": f"Bearer {auth.create_access_token(subject)}"}


def _by_execution(items):
    return {item["execution_id"]: item for item in items if item["kind"] != "chat"}


def test_refunded_analyses_count_zero_and_show_refunded(tmp_path):
    Session, client = _client(tmp_path)
    with Session() as db:
        user = User(email="h@example.com", name="H")
        db.add(user)
        db.commit()
        ok, failed_id = token_service.deduct_for_analysis(user.id, "AAPL", db)
        assert ok
        ok, duplicate_id = token_service.deduct_for_analysis(user.id, "TSLA", db)
        assert ok
        ok, kept_id = token_service.deduct_for_analysis(user.id, "MSFT", db)
        assert ok
        db.get(Execution, failed_id).status = "failed"
        db.commit()
        assert token_service.refund_for_failed_execution(failed_id, db)
        # A duplicate refund deletes the Execution row.
        token_service.refund_for_execution(user.id, duplicate_id, db)
        assert db.get(Execution, duplicate_id) is None
        db.get(Execution, kept_id).status = "completed"
        db.commit()
        subject = user.auth_subject

    body = client.get("/api/tokens/usage-history", headers=_headers(subject)).json()
    breakdown = client.get("/api/tokens/usage-breakdown", headers=_headers(subject)).json()

    summary = body["summary"]
    assert summary["analysis_platform_tokens"] == token_service.COST_PER_ANALYSIS
    assert summary["analysis_platform_tokens"] == breakdown["analysis_cost"]
    assert summary["total_platform_tokens"] == token_service.COST_PER_ANALYSIS
    assert sum(day["analysis_platform_tokens"] for day in body["daily_trend"]) == token_service.COST_PER_ANALYSIS

    items = _by_execution(body["items"])
    assert len(items) == 3
    for ex_id in (failed_id, duplicate_id):
        assert items[ex_id]["status"] == "refunded"
        assert items[ex_id]["platform_tokens"] == 0
    assert items[kept_id]["status"] == "completed"
    assert items[kept_id]["platform_tokens"] == token_service.COST_PER_ANALYSIS


def test_refunded_digest_counts_zero_and_shows_refunded(tmp_path):
    Session, client = _client(tmp_path)
    with Session() as db:
        user = User(email="d@example.com", name="D")
        db.add(user)
        db.commit()
        ok, failed_id = token_service.deduct_for_digest(user.id, f"{user.id}:2026-12-09", db)
        assert ok
        ok, kept_id = token_service.deduct_for_digest(user.id, f"{user.id}:2026-12-10", db)
        assert ok
        db.get(Execution, failed_id).status = "failed"
        db.get(Execution, kept_id).status = "completed"
        db.commit()
        assert token_service.refund_for_failed_digest(failed_id, db)
        subject = user.auth_subject

    body = client.get("/api/tokens/usage-history", headers=_headers(subject)).json()
    breakdown = client.get("/api/tokens/usage-breakdown", headers=_headers(subject)).json()

    summary = body["summary"]
    assert summary["digest_platform_tokens"] == token_service.COST_PER_DIGEST
    assert summary["digest_platform_tokens"] == breakdown["digest_cost"]
    assert summary["total_platform_tokens"] == token_service.COST_PER_DIGEST
    assert sum(day["digest_platform_tokens"] for day in body["daily_trend"]) == token_service.COST_PER_DIGEST

    items = _by_execution(body["items"])
    assert items[failed_id]["status"] == "refunded"
    assert items[failed_id]["platform_tokens"] == 0
    assert items[kept_id]["status"] == "completed"
    assert items[kept_id]["platform_tokens"] == token_service.COST_PER_DIGEST


def test_refunds_by_execution_filters_by_ids_and_since(tmp_path):
    from datetime import datetime, timedelta

    from models.db_models import Usage
    from services.usage_service import refunds_by_execution

    Session, _client_ = _client(tmp_path)
    now = datetime(2026, 12, 16, 12, 0)
    with Session() as db:
        user = User(email="r@example.com", name="R")
        other = User(email="o@example.com", name="O")
        db.add_all([user, other])
        db.commit()

        def row(user_id, amount, ex_id, when, *, kind="refund", entity="execution"):
            db.add(Usage(
                user_id=user_id, amount=amount, balance_after=0,
                transaction_type=kind, related_entity_type=entity,
                related_entity_id=ex_id, created_at=when,
            ))

        row(user.id, 60, 1, now)
        row(user.id, 40, 1, now - timedelta(days=40))  # two partial refunds, one old
        row(user.id, 25, 2, now)
        row(user.id, 30, 3, now - timedelta(days=40))  # old refund only
        row(user.id, -100, 1, now, kind="analysis_cost")  # charges are not refunds
        row(user.id, 50, 4, now, entity="chat_message")  # not an execution refund
        row(other.id, 99, 1, now)  # another user's refund
        db.commit()

        assert refunds_by_execution(db, user.id) == {1: 100, 2: 25, 3: 30}
        assert refunds_by_execution(db, user.id, execution_ids=[1, 3]) == {1: 100, 3: 30}
        assert refunds_by_execution(db, user.id, execution_ids=[]) == {}
        since = now - timedelta(days=30)
        assert refunds_by_execution(db, user.id, since=since) == {1: 60, 2: 25}
        assert refunds_by_execution(db, user.id, execution_ids=[1, 3], since=since) == {1: 60}
        # A query of ids stays a subquery in SQL, so profile stats can pass
        # every charged run without hitting SQLite's bound-variable cap.
        ids_query = db.query(Usage.related_entity_id).filter(
            Usage.user_id == user.id, Usage.transaction_type == "analysis_cost"
        )
        assert refunds_by_execution(db, user.id, execution_ids=ids_query) == {1: 100}


def test_user_stats_handle_more_charged_runs_than_sqlite_variable_cap(tmp_path):
    from datetime import datetime

    from models.db_models import Usage
    from services.me_service import get_user_stats

    Session, _client_ = _client(tmp_path)
    with Session() as db:
        user = User(email="heavy@example.com", name="Heavy")
        db.add(user)
        db.commit()
        now = datetime(2026, 12, 16, 12, 0)
        db.bulk_insert_mappings(Usage, [
            dict(user_id=user.id, amount=-1, balance_after=0,
                 transaction_type="analysis_cost", related_entity_type="execution",
                 related_entity_id=i, created_at=now)
            for i in range(1, 40001)
        ] + [dict(user_id=user.id, amount=1, balance_after=0,
                  transaction_type="refund", related_entity_type="execution",
                  related_entity_id=7, created_at=now)])
        db.commit()

        assert get_user_stats(db, user.id)["tokens_spent_on_analyses"] == 39999
