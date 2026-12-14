"""A lost "failed" write must not leave a run "running", unrefunded and blocking its ticker."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database
from models.db_models import AnalysisJob, Execution, Usage, User
from services import analysis_service, data_cache, report_service, token_service

DATE = "2026-10-05"


class _NoopExecutor:
    """Accepts jobs without running them, so a started run stays queued with a live entry."""

    def submit(self, fn, *args, **kwargs):
        future = SimpleNamespace(add_done_callback=lambda _cb: None)
        return future


@pytest.fixture
def rt(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(report_service, "SessionLocal", sessions)
    monkeypatch.setattr(data_cache, "_store", data_cache._SQLiteTTLStore(str(tmp_path / "cache.sqlite"), 128))
    monkeypatch.setattr(analysis_service, "_FAIL_WRITE_RETRY_DELAYS", (0.0, 0.0, 0.0))
    with sessions() as db:
        db.add(User(id=1, email="fail-write-test@example.com", hashed_password="x"))
        db.commit()
        token_service.record_transaction(1, 10000, "initial_balance", db)
    service = analysis_service.AnalysisService(str(tmp_path / "results"), executor=_NoopExecutor())

    def charge(ticker):
        with sessions() as db:
            ok, run_id = token_service.deduct_for_analysis(1, ticker, db)
            assert ok
            return run_id

    def state(run_id):
        with sessions() as db:
            row = db.get(Execution, run_id)
            job = db.get(AnalysisJob, run_id)
            refunds = [u.amount for u in db.query(Usage).filter_by(
                related_entity_id=run_id, transaction_type="refund").all()]
            return row.status, (job.active_key if job else None), refunds

    yield SimpleNamespace(sessions=sessions, service=service, charge=charge, state=state)
    engine.dispose()


def test_failed_status_write_is_retried_and_run_ends_failed_and_refunded(rt, monkeypatch):
    run_id = rt.charge("LOCK")
    assert rt.service.start_analysis("LOCK", DATE, run_id) == (run_id, False)
    real_update = analysis_service.update_execution_status
    calls = []

    def flaky_update(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return real_update(*args, **kwargs)

    monkeypatch.setattr(analysis_service, "update_execution_status", flaky_update)
    rt.service._fail_analysis(run_id, "boom")

    assert len(calls) == 2
    assert rt.state(run_id) == ("failed", None, [token_service.COST_PER_ANALYSIS])


def _orphan_running_job(rt, ticker):
    """A run whose failure write was lost: the job holds the key but no worker is left."""
    run_id = rt.charge(ticker)
    assert rt.service.start_analysis(ticker, DATE, run_id) == (run_id, False)
    with rt.service._lock:
        rt.service.running_analyses.pop(run_id)
    with rt.sessions() as db:
        db.get(Execution, run_id).status = "running"
        db.commit()
    return run_id


def test_stale_job_without_live_worker_does_not_block_a_new_start(rt):
    old_id = _orphan_running_job(rt, "STALE")
    assert rt.state(old_id)[:2] == ("running", f"STALE:{DATE}")

    new_id = rt.charge("STALE")
    assert rt.service.start_analysis("STALE", DATE, new_id) == (new_id, False)

    assert new_id != old_id
    assert rt.state(old_id) == ("failed", None, [token_service.COST_PER_ANALYSIS])
    with rt.sessions() as db:
        assert db.get(Execution, old_id).error_message == analysis_service.STALE_RUN_ERROR
    assert rt.state(new_id) == ("queued", f"STALE:{DATE}", [])
    assert rt.service.has_live_worker(new_id)


def test_job_with_live_worker_still_returns_existing(rt):
    run_id = rt.charge("LIVE")
    assert rt.service.start_analysis("LIVE", DATE, run_id) == (run_id, False)
    # Bypass the in-memory (ticker, date) shortcut so the durable job row decides.
    rt.service.running_analyses[run_id]["status"] = "other"
    assert rt.service.has_live_worker(run_id)

    duplicate_id = rt.charge("LIVE")
    assert rt.service.start_analysis("LIVE", DATE, duplicate_id) == (run_id, True)
    assert rt.state(run_id) == ("queued", f"LIVE:{DATE}", [])
