"""deduct_for_analysis and deduct_for_digest share one charge flow; both must
keep writing exactly the rows they wrote before it was merged."""
import json
import sys
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base
from models.db_models import Execution, Usage, User
from services import token_service


def _session(tmp_path, balance):
    engine = create_engine(
        f"sqlite:///{tmp_path}/tokens.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    user = User(email="a@example.com", name="A", token_balance=balance)
    db.add(user)
    db.commit()
    return db, user.id


def _cost_rows(db, user_id):
    return (
        db.query(Usage)
        .filter(Usage.user_id == user_id, Usage.transaction_type != "initial_balance")
        .all()
    )


def test_analysis_charge_writes_ticker_execution_and_cost_row(tmp_path):
    db, uid = _session(tmp_path, 1000)
    ok, ex_id = token_service.deduct_for_analysis(uid, "aapl", db)
    assert ok and ex_id is not None

    ex = db.get(Execution, ex_id)
    assert (ex.execution_type, ex.subject_type, ex.subject_id, ex.creator_id) == (
        "ticker", "ticker", "AAPL", uid,
    )
    (tx,) = _cost_rows(db, uid)
    assert tx.transaction_type == "analysis_cost"
    assert tx.amount == -token_service.COST_PER_ANALYSIS
    assert (tx.related_entity_type, tx.related_entity_id) == ("execution", ex_id)
    assert json.loads(tx.metadata_json) == {"ticker": "AAPL", "execution_id": ex_id}
    assert tx.description == "Analysis run for AAPL"
    assert token_service.get_balance_from_ledger(uid, db) == 1000 - token_service.COST_PER_ANALYSIS


def test_digest_charge_writes_user_date_execution_and_cost_row(tmp_path):
    db, uid = _session(tmp_path, 1000)
    slot = f"{uid}:2026-12-16"
    ok, ex_id = token_service.deduct_for_digest(uid, slot, db)
    assert ok and ex_id is not None

    ex = db.get(Execution, ex_id)
    assert (ex.execution_type, ex.subject_type, ex.subject_id, ex.creator_id) == (
        "daily_digest", "user_date", slot, uid,
    )
    (tx,) = _cost_rows(db, uid)
    assert tx.transaction_type == "digest_cost"
    assert tx.amount == -token_service.COST_PER_DIGEST
    assert (tx.related_entity_type, tx.related_entity_id) == ("execution", ex_id)
    assert json.loads(tx.metadata_json) == {"subject_id": slot, "execution_id": ex_id}
    assert tx.description == f"Daily digest for {slot}"
    assert token_service.get_balance_from_ledger(uid, db) == 1000 - token_service.COST_PER_DIGEST


def test_both_refuse_on_insufficient_balance_without_writing(tmp_path):
    # One token short of the cheaper charge, so both must refuse.
    db, uid = _session(tmp_path, token_service.COST_PER_DIGEST - 1)

    assert token_service.deduct_for_analysis(uid, "AAPL", db) == (False, None)
    assert token_service.deduct_for_digest(uid, f"{uid}:2026-12-16", db) == (False, None)

    assert db.query(Execution).count() == 0
    assert _cost_rows(db, uid) == []
    assert token_service.get_balance_from_ledger(uid, db) == token_service.COST_PER_DIGEST - 1


def test_unknown_user_is_refused_without_writing(tmp_path):
    db, uid = _session(tmp_path, 1000)
    assert token_service.deduct_for_analysis(uid + 99, "AAPL", db) == (False, None)
    assert token_service.deduct_for_digest(uid + 99, "x:2026-12-16", db) == (False, None)
    assert db.query(Execution).count() == 0
    assert db.query(Usage).count() == 0
