"""A failed analysis must not show users its raw exception text (host names, ports,
provider errors); the raw text stays in Execution.error_message for admins and logs."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import config
import database
import data_layer
import processing
from models.db_models import Execution, User
from services import analysis_service, data_cache, report_service, token_service
from services.analysis_executor import AnalysisExecutor

RAW_ERROR = "HTTPConnectionPool(host='info-service.internal', port=8000): Read timed out"
FIXED = "Analysis failed. Any charge is refunded."


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(report_service, "SessionLocal", sessions)
    monkeypatch.setattr(data_cache, "_store", data_cache._SQLiteTTLStore(str(tmp_path / "cache.sqlite"), 128))
    monkeypatch.setattr(config, "BUILD_ON_PRIOR_ANALYSIS", False)
    monkeypatch.setattr(config, "WRITE_AI_REPORTS_TO_RESULTS", False)
    gateway = SimpleNamespace(get_quote=lambda _ticker: {})
    monkeypatch.setattr(data_layer, "get_data_gateway", lambda: gateway)
    monkeypatch.setattr(processing, "get_ticker_event_summary", lambda *a, **kw: SimpleNamespace(event_score=0, dominant_events=[]))
    monkeypatch.setattr(analysis_service, "_has_sec_data", lambda _ticker: True)
    monkeypatch.setattr(analysis_service, "_has_fundamental_data", lambda _ticker: True)
    monkeypatch.setattr(analysis_service, "get_config_from_env", lambda _overrides: {})
    monkeypatch.setattr(analysis_service, "notify_subscribers_new_report", Mock())

    with sessions() as db:
        db.add(User(id=1, email="redaction-test@example.com", hashed_password="x"))
        db.commit()
        token_service.record_transaction(1, 10000, "initial_balance", db)

    rt = SimpleNamespace(stream=None)

    class FakeGraph:
        def __init__(self, *, config, **kwargs):
            self.config = config
            self.propagator = SimpleNamespace(
                create_initial_state=lambda ticker, date: {"ticker": ticker},
                get_graph_args=lambda **kw: {},
            )
            self.graph = SimpleNamespace(stream=lambda state, **kw: rt.stream())

        def close(self):
            pass

    monkeypatch.setattr(analysis_service, "TradingAgentsGraph", FakeGraph)
    executor = AnalysisExecutor(max_workers=1)
    service = analysis_service.AnalysisService(str(tmp_path / "results"), executor=executor)

    def run(ticker):
        frames, infos = [], []

        def callback(message, info):
            frames.append(dict(message))
            infos.append(copy.deepcopy({k: info.get(k) for k in ("error", "live_activities")}))

        with sessions() as db:
            ok, run_id = token_service.deduct_for_analysis(1, ticker, db)
            assert ok
        service.start_analysis(ticker, "2026-10-05", run_id, progress_callback=callback)
        executor.shutdown(wait=True)
        with sessions() as db:
            stored = db.get(Execution, run_id).error_message
        return run_id, frames, infos, stored

    rt.service, rt.run = service, run
    yield rt
    executor.shutdown(wait=True)
    engine.dispose()


def test_raw_exception_is_hidden_from_status_and_websocket_but_kept_for_admins(runtime):
    def fail():
        raise RuntimeError(RAW_ERROR)
        yield
    runtime.stream = fail
    run_id, frames, infos, stored = runtime.run("FAIL")

    status_error = runtime.service.get_analysis_status(run_id)["error"]
    assert status_error == FIXED
    assert "internal" not in status_error and "HTTPConnectionPool" not in status_error

    error_frames = [f for f in frames if f.get("type") == "error"]
    assert error_frames == [{"type": "error", "error": FIXED}]
    # The live activity feed and live "error" field reach the user too.
    last = infos[-1]
    assert last["error"] == FIXED
    assert all(RAW_ERROR not in str(a) and "internal" not in str(a) for a in last["live_activities"])

    # Admin views read the DB row, which still holds the raw text.
    assert stored == RAW_ERROR


def test_cancelled_run_still_shows_cancelled(runtime):
    def cancel():
        from services.data_cache import set_stop_requested
        set_stop_requested(run_ids[0])
        yield {}
    run_ids = []
    original_start = runtime.service.start_analysis

    def start(ticker, date, run_id, **kw):
        run_ids.append(run_id)
        return original_start(ticker, date, run_id, **kw)
    runtime.service.start_analysis = start
    runtime.stream = cancel
    run_id, frames, _infos, stored = runtime.run("STOP")

    assert stored == "Analysis cancelled"
    assert runtime.service.get_analysis_status(run_id)["error"] == "Analysis cancelled"
    assert [f for f in frames if f.get("type") == "error"] == [{"type": "error", "error": "Analysis cancelled"}]


@pytest.mark.parametrize("message", [
    "Analysis cancelled", "Analysis cancelled before starting",
    "Server stopped before this analysis could start", "Unable to start analysis",
    "Server restarted before this operation completed. Any charge is refunded.",
])
def test_fixed_server_messages_pass_through(message):
    assert analysis_service.user_facing_error(message) == message


@pytest.mark.parametrize("message", [RAW_ERROR, "boom", "", "Analysis cancelled: host=db.internal"])
def test_anything_else_becomes_the_fixed_message(message):
    assert analysis_service.user_facing_error(message) == FIXED
