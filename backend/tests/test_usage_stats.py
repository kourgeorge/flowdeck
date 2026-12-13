"""GET /api/tokens/usage-stats: spent/earned reflect what the user really paid.

Chat holds (chat_reserve / chat_release) are left out, and refunds lower
spending instead of counting as earnings.
"""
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


def _stats(tmp_path, rows):
    engine = create_engine(
        f"sqlite:///{tmp_path}/usage.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        user = User(email="a@example.com", name="A")
        db.add(user)
        db.commit()
        balance = 0
        for tx_type, amount in rows:
            balance += amount
            db.add(Usage(
                user_id=user.id, amount=amount, balance_after=balance,
                transaction_type=tx_type,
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
    resp = TestClient(app).get("/api/tokens/usage-stats", headers=headers)
    assert resp.status_code == 200
    return resp.json()


def test_usage_stats_ignores_chat_hold_and_release(tmp_path):
    body = _stats(tmp_path, [
        ("initial_balance", 1000),
        ("chat_reserve", -20),
        ("chat_release", 20),
        ("chat_cost", -3),
    ])
    assert body["total_spent"] == 3
    assert body["total_earned"] == 1000
    assert body["net_balance_change"] == 997
    # by_type keeps the raw sums so the response stays compatible.
    assert body["by_type"] == {
        "initial_balance": 1000, "chat_reserve": -20,
        "chat_release": 20, "chat_cost": -3,
    }


def test_usage_stats_refunded_analysis_nets_to_zero(tmp_path):
    body = _stats(tmp_path, [("analysis_cost", -200), ("refund", 200)])
    assert body["total_spent"] == 0
    assert body["total_earned"] == 0
    assert body["net_balance_change"] == 0


def test_usage_stats_open_hold_counts_as_nothing_spent(tmp_path):
    body = _stats(tmp_path, [("initial_balance", 1000), ("chat_reserve", -20)])
    assert body["total_spent"] == 0
    assert body["total_earned"] == 1000
    assert body["net_balance_change"] == 980


def test_analytics_totals_count_operations_with_unknown_cost(tmp_path):
    # Admin analytics keep the priced total but say how many operations had an
    # unpriced model, so $0.40 reads as "at least $0.40", not the whole bill.
    import json
    from datetime import datetime

    from models.db_models import OperationCost
    from routers.admin import AnalyticsCostBreakdownResponse
    from services import analytics_service

    engine = create_engine(f"sqlite:///{tmp_path}/analytics.db")
    Base.metadata.create_all(engine)
    now = datetime.utcnow()
    with sessionmaker(bind=engine)() as db:
        db.add(User(id=1, email="a@example.com", name="A"))
        db.add(OperationCost(source_key="execution:1:a", operation_type="analysis", operation_id=1,
            user_id=1, subject="AAPL", occurred_at=now, cost_usd=0.4, total_tokens=100,
            model_usage_json=json.dumps([{"model": "gpt-4o", "provider": "openai",
                                          "cost_usd": 0.4, "total_tokens": 100}])))
        db.add(OperationCost(source_key="execution:2:a", operation_type="analysis", operation_id=2,
            user_id=1, subject="MSFT", occurred_at=now, cost_usd=0.0, total_tokens=100,
            model_usage_json=json.dumps([{"model": "gpt-6", "provider": "openai", "cost_usd": 0.0,
                                          "total_tokens": 100, "cost_unknown": True}])))
        db.commit()

        breakdown = analytics_service.get_cost_breakdown_by_operation(db)
        assert breakdown["total_cost_usd"] == 0.4
        assert breakdown["unknown_cost_operations"] == 1
        analysis = next(op for op in breakdown["operations"] if op["operation_type"] == "analysis")
        assert analysis["unknown_cost_count"] == 1
        assert AnalyticsCostBreakdownResponse(**breakdown).unknown_cost_operations == 1

        user = analytics_service.get_cost_per_user(db)["users"][0]
        assert user["total_cost_usd"] == 0.4 and user["unknown_cost_count"] == 1
        daily = analytics_service.get_usage_trends(db)["daily_data"]
        assert sum(d["unknown_cost_count"] for d in daily) == 1
        expensive = {op["operation_id"]: op for op in analytics_service.get_most_expensive_operations(db)["operations"]}
        assert expensive[2]["cost_unknown"] is True and expensive[1]["cost_unknown"] is False
        models = {m["model"]: m for m in analytics_service.get_model_usage_distribution(db)["models"]}
        assert models["gpt-6"]["unknown_cost_count"] == 1
    engine.dispose()
