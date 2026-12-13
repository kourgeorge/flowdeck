"""The major-ticker sync must survive one ticker whose analysis fails to start.

A raise from ``start_analysis`` (e.g. "database is locked") used to stop the loop, so every
ticker after it went without a report, and left the placeholder run "running" until restart.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import sync_major_stocks
from database import Base
from models.db_models import Execution, User
from services import event_monitor_service as ems


class _StartFailsFor:
    def __init__(self, failing: str):
        self.failing = failing
        self.calls = []

    def start_analysis(self, **kwargs):
        self.calls.append(kwargs["ticker"])
        if kwargs["ticker"] == self.failing:
            raise RuntimeError("database is locked")
        return (kwargs.get("analysis_run_id"), False)


def test_one_failed_start_is_marked_failed_and_the_rest_still_start():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    db.add(User(id=1, email="system@example.test", hashed_password="x"))
    db.commit()
    service = _StartFailsFor("MSFT")

    try:
        sync_major_stocks.run_analyses_for_tickers(
            ["AAPL", "MSFT", "NVDA"],
            "2026-12-13",
            service,
            db=db,
            creator_id=1,
            llm_provider="azure",
            wait_for_completion=False,
        )

        assert service.calls == ["AAPL", "MSFT", "NVDA"]
        runs = {e.subject_id: e for e in db.query(Execution).all()}
        assert runs["MSFT"].status == "failed"
        assert runs["MSFT"].error_message == ems.START_FAILED_MESSAGE
        assert runs["AAPL"].status == "running"
        assert runs["NVDA"].status == "running"
    finally:
        db.close()
        engine.dispose()
