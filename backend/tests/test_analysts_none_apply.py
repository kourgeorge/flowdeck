"""An API run asking only for analysts that get filtered out (SEC on a non-filer,
Fundamentals on an ETF) must fail with a message saying why, not the generic
"Analysis failed" from the graph's ValueError on an empty analyst list (T-305)."""

from __future__ import annotations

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

START_BALANCE = 10000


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
    # "SPY" stands in for an ETF (no fundamentals), "NOFILE" for a non-filer (no SEC data).
    monkeypatch.setattr(analysis_service, "_has_sec_data", lambda t: t != "NOFILE")
    monkeypatch.setattr(analysis_service, "_has_fundamental_data", lambda t: t != "SPY")
    monkeypatch.setattr(analysis_service, "get_config_from_env", lambda _overrides: {})
    monkeypatch.setattr(analysis_service, "notify_subscribers_new_report", Mock())

    with sessions() as db:
        db.add(User(id=1, email="none-apply-test@example.com", hashed_password="x"))
        db.commit()
        token_service.record_transaction(1, START_BALANCE, "initial_balance", db)

    built = []

    class FakeGraph:
        def __init__(self, *, selected_analysts, config, **kwargs):
            if not selected_analysts:
                raise ValueError("no analysts")
            built.append(list(selected_analysts))
            self.config = config
            self.propagator = SimpleNamespace(
                create_initial_state=lambda ticker, date: {"ticker": ticker},
                get_graph_args=lambda **kw: {},
            )
            self.graph = SimpleNamespace(stream=lambda state, **kw: iter(()))

        def close(self):
            pass

    monkeypatch.setattr(analysis_service, "TradingAgentsGraph", FakeGraph)
    executor = AnalysisExecutor(max_workers=1)
    service = analysis_service.AnalysisService(str(tmp_path / "results"), executor=executor)

    def run(ticker, analysts):
        with sessions() as db:
            ok, run_id = token_service.deduct_for_analysis(1, ticker, db)
            assert ok
            assert token_service.get_balance(1, db) < START_BALANCE
        service.start_analysis(ticker, "2026-12-10", run_id, analysts=analysts)
        executor.shutdown(wait=True)
        with sessions() as db:
            execution = db.get(Execution, run_id)
            return run_id, execution.status, execution.error_message, token_service.get_balance(1, db)

    rt = SimpleNamespace(service=service, run=run, built=built)
    yield rt
    executor.shutdown(wait=True)
    engine.dispose()


@pytest.mark.parametrize("ticker, analysts", [("SPY", ["fundamentals"]), ("NOFILE", ["sec"])])
def test_no_applicable_analyst_fails_with_reason_and_refunds(runtime, ticker, analysts):
    run_id, status, stored, balance = runtime.run(ticker, analysts)

    assert status == "failed"
    assert stored == analysis_service.NO_ANALYSTS_APPLY_ERROR
    assert runtime.service.get_analysis_status(run_id)["error"] == analysis_service.NO_ANALYSTS_APPLY_ERROR
    assert runtime.built == []
    assert balance == START_BALANCE


def test_message_passes_user_facing_filter_unchanged():
    msg = analysis_service.NO_ANALYSTS_APPLY_ERROR
    assert analysis_service.user_facing_error(msg) == msg


def test_partial_filter_still_runs_remaining_analysts(runtime):
    _run_id, _status, stored, _balance = runtime.run("NOFILE", ["market", "sec"])

    assert runtime.built == [["market"]]
    assert stored != analysis_service.NO_ANALYSTS_APPLY_ERROR
