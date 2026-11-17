"""Account stats read analysis spend from the ledger, not runs x 200."""
import sys
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base
from models.db_models import Execution, User
from services import me_service, token_service


def _session(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/stats.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_digests_not_counted_and_refunded_analysis_costs_nothing(tmp_path):
    db = _session(tmp_path)
    user = User(email="a@example.com", name="A")
    db.add(user)
    db.commit()

    for day in ("2026-11-01", "2026-11-02", "2026-11-03"):
        ok, _ = token_service.deduct_for_digest(user.id, f"{user.id}:{day}", db)
        assert ok
    ok, ex_id = token_service.deduct_for_analysis(user.id, "AAPL", db)
    assert ok

    stats = me_service.get_user_stats(db, user.id)
    assert stats["analyses_created"] == 1
    assert stats["tokens_spent_on_analyses"] == 200

    ex = db.query(Execution).filter(Execution.id == ex_id).first()
    ex.status = "failed"
    db.commit()
    assert token_service.refund_for_failed_execution(ex_id, db)

    stats = me_service.get_user_stats(db, user.id)
    assert stats["analyses_created"] == 1
    assert stats["tokens_spent_on_analyses"] == 0
    db.close()
