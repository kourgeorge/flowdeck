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


# --- Losing the start race, and waiting on each run ------------------------------------------
#
# The sync waits on each run before starting the next so paid model calls are paced. Those
# branches need a fake clock: a real time.sleep(10) per poll would make the suite crawl.


class _FakeClock:
    """Stands in for the ``time`` module inside sync_major_stocks; sleep just moves the clock."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _StatusSequence:
    """get_analysis_status returns the given values in order, then repeats the last one."""

    def __init__(self, statuses, start_result=None):
        self.statuses = list(statuses)
        self.polled = []
        self.start_result = start_result

    def get_analysis_status(self, analysis_run_id):
        self.polled.append(analysis_run_id)
        value = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return None if value is None else {"status": value}

    def start_analysis(self, **kwargs):
        if self.start_result is None:
            return (kwargs["analysis_run_id"], False)
        return self.start_result


def _memory_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    db.add(User(id=1, email="system@example.test", hashed_password="x"))
    db.commit()
    return engine, db


def test_losing_the_start_race_deletes_only_the_new_placeholder_and_waits_on_the_other_run(monkeypatch):
    monkeypatch.setattr(sync_major_stocks, "time", _FakeClock())
    engine, db = _memory_db()
    other = Execution(execution_type="ticker", subject_type="ticker", creator_id=1, subject_id="AAPL", status="running")
    db.add(other)
    db.commit()
    other_id = other.id
    service = _StatusSequence(["running", "completed"], start_result=(other_id, True))

    try:
        sync_major_stocks.run_analyses_for_tickers(
            ["AAPL"], "2026-12-16", service, db=db, creator_id=1, llm_provider="azure",
            poll_interval_seconds=5, completion_timeout_seconds=60,
        )

        assert [e.id for e in db.query(Execution).all()] == [other_id]
        assert service.polled == [other_id, other_id]
    finally:
        db.close()
        engine.dispose()


def test_winning_the_start_race_keeps_the_placeholder_and_waits_on_it(monkeypatch):
    monkeypatch.setattr(sync_major_stocks, "time", _FakeClock())
    engine, db = _memory_db()
    service = _StatusSequence(["completed"])

    try:
        sync_major_stocks.run_analyses_for_tickers(
            ["AAPL"], "2026-12-16", service, db=db, creator_id=1, llm_provider="azure",
        )

        runs = db.query(Execution).all()
        assert [e.subject_id for e in runs] == ["AAPL"]
        assert service.polled == [runs[0].id]
    finally:
        db.close()
        engine.dispose()


def test_wait_stops_at_once_on_completed(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sync_major_stocks, "time", clock)
    service = _StatusSequence(["completed"])
    sync_major_stocks._wait_for_analysis(service, 7, poll_interval_seconds=5, timeout_seconds=60)
    assert (service.polled, clock.sleeps) == ([7], [])


def test_wait_stops_at_once_on_error(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sync_major_stocks, "time", clock)
    service = _StatusSequence(["error"])
    sync_major_stocks._wait_for_analysis(service, 7, poll_interval_seconds=5, timeout_seconds=60)
    assert (service.polled, clock.sleeps) == ([7], [])


def test_wait_stops_at_once_when_the_run_is_gone(monkeypatch):
    # None means the run row was deleted (or is not a ticker run); polling on cannot help.
    clock = _FakeClock()
    monkeypatch.setattr(sync_major_stocks, "time", clock)
    service = _StatusSequence([None])
    sync_major_stocks._wait_for_analysis(service, 7, poll_interval_seconds=5, timeout_seconds=60)
    assert (service.polled, clock.sleeps) == ([7], [])


def test_wait_keeps_polling_through_queued_and_running(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sync_major_stocks, "time", clock)
    service = _StatusSequence(["queued", "running", "running", "completed"])
    sync_major_stocks._wait_for_analysis(service, 7, poll_interval_seconds=5, timeout_seconds=60)
    assert (service.polled, clock.sleeps) == ([7, 7, 7, 7], [5, 5, 5])


def test_wait_gives_up_at_the_timeout_on_a_run_that_never_finishes(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sync_major_stocks, "time", clock)
    service = _StatusSequence(["running"])
    sync_major_stocks._wait_for_analysis(service, 7, poll_interval_seconds=10, timeout_seconds=30)
    # Polls at t=0, 10, 20; at t=30 the deadline is reached and it stops without another poll.
    assert (service.polled, clock.now) == ([7, 7, 7], 1030.0)


def test_wait_with_zero_timeout_does_not_poll(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(sync_major_stocks, "time", clock)
    service = _StatusSequence(["running"])
    sync_major_stocks._wait_for_analysis(service, 7, poll_interval_seconds=10, timeout_seconds=0)
    assert service.polled == []


def test_failed_run_with_a_stale_cancelled_cache_entry_reaches_the_wait_as_error(tmp_path, monkeypatch):
    # _wait_for_analysis stops only on "completed"/"error". That is enough because
    # get_analysis_status maps a stored "failed" (stops included) to "error", even while a
    # live "cancelled" entry is still in the shared cache. If that mapping ever changed, the
    # sync would wait out the full hour on a dead run.
    import database
    from services import data_cache
    from services.analysis_service import AnalysisService

    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(data_cache, "_store", data_cache._SQLiteTTLStore(str(tmp_path / "cache.sqlite"), 128))
    with sessions() as db:
        db.add(Execution(id=5, execution_type="ticker", subject_type="ticker", creator_id=1, subject_id="AAPL",
                         status="failed", error_message="Analysis cancelled"))
        db.commit()
    data_cache.set_analysis_status("ticker", 5, {"analysis_run_id": 5, "status": "cancelled"})
    clock = _FakeClock()
    monkeypatch.setattr(sync_major_stocks, "time", clock)
    service = AnalysisService()

    try:
        assert service.get_analysis_status(5)["status"] == "error"
        sync_major_stocks._wait_for_analysis(service, 5, poll_interval_seconds=10, timeout_seconds=60)
        assert clock.sleeps == []
    finally:
        engine.dispose()
