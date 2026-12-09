"""GET /api/tokens/usage-breakdown: total_llm_tokens counts every transaction type, not only chat."""
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
from database import Base, get_db
from models.db_models import Usage, User
from routers import tokens


def test_total_llm_tokens_sums_chat_analysis_and_digest(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/usage.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        user = User(email="a@example.com", name="A")
        db.add(user)
        db.commit()
        for tx_type, amount, llm in [
            ("chat_cost", -1, 100),
            ("analysis_cost", -10, 200),
            ("digest_cost", -5, 300),
        ]:
            db.add(Usage(
                user_id=user.id, amount=amount, balance_after=1000,
                llm_tokens=llm, transaction_type=tx_type,
            ))
        db.commit()
        subject = user.auth_subject

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(tokens.router)
    app.dependency_overrides[get_db] = _get_db
    headers = {"Authorization": f"Bearer {auth.create_access_token(subject)}"}

    resp = TestClient(app).get("/api/tokens/usage-breakdown", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_llm_tokens"] == 600
    assert body["chat_cost"] == 1
    assert body["analysis_cost"] == 10
    assert body["digest_cost"] == 5


def test_refunded_analysis_and_digest_do_not_count_as_spent(tmp_path):
    from models.db_models import Execution
    from services import token_service

    engine = create_engine(
        f"sqlite:///{tmp_path}/usage.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        user = User(email="r@example.com", name="R")
        db.add(user)
        db.commit()
        ok, failed_analysis = token_service.deduct_for_analysis(user.id, "AAPL", db)
        assert ok
        ok, failed_digest = token_service.deduct_for_digest(user.id, f"{user.id}:2026-12-09", db)
        assert ok
        ok, kept_analysis = token_service.deduct_for_analysis(user.id, "MSFT", db)
        assert ok
        for ex_id in (failed_analysis, failed_digest):
            db.get(Execution, ex_id).status = "failed"
        db.commit()
        assert token_service.refund_for_failed_execution(failed_analysis, db)
        assert token_service.refund_for_failed_digest(failed_digest, db)
        subject = user.auth_subject

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(tokens.router)
    app.dependency_overrides[get_db] = _get_db
    headers = {"Authorization": f"Bearer {auth.create_access_token(subject)}"}

    body = TestClient(app).get("/api/tokens/usage-breakdown", headers=headers).json()
    # Only the unrefunded MSFT analysis is real spend.
    assert body["analysis_cost"] == token_service.COST_PER_ANALYSIS
    assert body["digest_cost"] == 0
    assert "refunds" not in body
