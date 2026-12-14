"""GET /api/tokens/transactions: transaction_type must be a type the ledger writes.

SKILL.md used to document transaction_type=analysis, which no row ever has, so
the call answered 200 with total 0 and read as "never charged". An unknown type
now gives 422 naming the allowed values.
"""
import re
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

ROWS = [
    ("initial_balance", 1000),
    ("analysis_cost", -200),
    ("chat_reserve", -20),
    ("chat_release", 20),
    ("chat_cost", -3),
]


def _client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/tx.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        user = User(email="a@example.com", name="A")
        db.add(user)
        db.commit()
        balance = 0
        for tx_type, amount in ROWS:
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
    client = TestClient(app)
    return lambda params: client.get("/api/tokens/transactions", params=params, headers=headers)


def test_unknown_type_gives_422_naming_allowed_values(tmp_path):
    resp = _client(tmp_path)({"transaction_type": "analysis"})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "analysis" in detail
    for tx_type in tokens.TRANSACTION_TYPES:
        assert tx_type in detail


def test_analysis_cost_returns_only_the_analysis_charge(tmp_path):
    resp = _client(tmp_path)({"transaction_type": "analysis_cost"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert [(t["transaction_type"], t["amount"]) for t in body["transactions"]] == [
        ("analysis_cost", -200)
    ]


def test_no_filter_returns_every_row(tmp_path):
    resp = _client(tmp_path)({})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == len(ROWS)
    assert sorted(t["transaction_type"] for t in body["transactions"]) == sorted(
        t for t, _ in ROWS
    )


def test_every_type_the_services_write_is_allowed():
    services = Path(__file__).resolve().parents[1] / "services"
    written = set()
    for path in services.glob("*.py"):
        src = path.read_text()
        # record_transaction(user_id, amount, "type", ...) -- the type may sit
        # on the next line, so the arguments are matched across newlines.
        written.update(re.findall(
            r"record_transaction\(\s*[^,()]+,\s*[^,()]+,\s*['\"](\w+)['\"]", src
        ))
        written.update(re.findall(r"transaction_type\s*=\s*['\"](\w+)['\"]", src))
    # Guard against the scan silently finding nothing.
    assert {"initial_balance", "chat_reserve", "admin_adjustment", "purchase"} <= written
    assert written <= set(tokens.TRANSACTION_TYPES), written - set(tokens.TRANSACTION_TYPES)
