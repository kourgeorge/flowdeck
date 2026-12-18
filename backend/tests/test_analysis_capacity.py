"""Exercise the production lifecycle with fake graphs and isolated SQLite files."""

from __future__ import annotations

import gc
from datetime import datetime, timezone
import sys
import threading
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import database
import data_layer
import processing
from auth import get_current_admin_user, get_current_user
from models.db_models import Execution, Usage, User
from services import analysis_service, data_cache, report_service, token_service
from services.analysis_executor import AnalysisExecutor, AnalysisQueueFull


COMPLETE_REPORTS = {key: "Synthetic persisted report" for key in (
    "market_report", "sentiment_report", "fundamentals_report", "technical_report",
    "sec_report", "valuation_report", "trader_investment_plan",
)}


@pytest.fixture
def runtime(tmp_path, monkeypatch, request):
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
    notify = Mock()
    monkeypatch.setattr(analysis_service, "notify_subscribers_new_report", notify)

    with sessions() as db:
        db.add(User(id=1, email="capacity-test@example.com", hashed_password="x"))
        db.commit()
        token_service.record_transaction(1, 10000, "initial_balance", db)

    rt = SimpleNamespace(
        sessions=sessions, created=[], closed=[], refs=[], releases=[],
        streams={}, init_error=None, notify=notify, gateway=gateway,
        workers=getattr(request, "param", 1),
    )

    class FakeGraph:
        def __init__(self, *, config, **kwargs):
            if rt.init_error:
                raise rt.init_error
            rt.created.append(len(rt.created) + 1)
            self.number = rt.created[-1]
            rt.refs.append(weakref.ref(self))
            self.config = config
            self.propagator = SimpleNamespace(
                create_initial_state=lambda ticker, date: {"ticker": ticker},
                get_graph_args=lambda **kw: {},
            )
            self.graph = SimpleNamespace(stream=self.stream)

        def stream(self, state, **kwargs):
            ticker = state["ticker"]
            if ticker in rt.streams:
                yield from rt.streams[ticker]()
            else:
                yield dict(COMPLETE_REPORTS)

        def close(self):
            rt.closed.append(self.number)

    monkeypatch.setattr(analysis_service, "TradingAgentsGraph", FakeGraph)
    executor = AnalysisExecutor(max_workers=rt.workers)
    rt.executor = executor
    rt.service = analysis_service.AnalysisService(str(tmp_path / "results"), executor=executor)

    def record(ticker, charged=False):
        with sessions() as db:
            if charged:
                ok, run_id = token_service.deduct_for_analysis(1, ticker, db)
                assert ok
                return run_id
            return token_service.record_analysis_run(1, ticker, db)

    def start(ticker, charged=False, callback=None):
        run_id = record(ticker, charged)
        rt.service.start_analysis(ticker, "2026-10-05", run_id, progress_callback=callback)
        return run_id

    def block(ticker):
        entered, release = threading.Event(), threading.Event()
        rt.releases.append(release)
        def stream():
            entered.set()
            assert release.wait(10), "Test did not release blocked analysis"
            yield dict(COMPLETE_REPORTS)
        rt.streams[ticker] = stream
        return entered, release

    def execution(run_id):
        with sessions() as db:
            row = db.get(Execution, run_id)
            return row.status, row.error_message

    def refunds(run_id):
        with sessions() as db:
            return [row.amount for row in db.query(Usage).filter_by(related_entity_id=run_id, transaction_type="refund").all()]

    rt.record, rt.start, rt.block, rt.execution, rt.refunds = record, start, block, execution, refunds
    yield rt
    for event in rt.releases:
        event.set()
    executor.shutdown(wait=True)
    engine.dispose()


@pytest.mark.parametrize("runtime", [1, 5], indirect=True)
def test_nine_run_batch_waits_before_graph_construction_and_releases_memory(runtime):
    rt = runtime
    blockers = [rt.block(f"T{i}") for i in range(rt.workers)]
    ids = [rt.start(f"T{i}") for i in range(9)]
    assert all(entered.wait(5) for entered, _release in blockers)
    # All slots run concurrently; the next job has no graph or LLM clients yet.
    assert len(rt.created) == rt.workers
    assert rt.service.get_analysis_status(ids[rt.workers])["status"] == "queued"
    assert rt.service.get_analysis_status(ids[-1])["status"] == "queued"
    assert data_cache.get_running_analysis_run_id_for_ticker("ticker", "T8") == ids[-1]
    assert len(data_cache.list_running_analyses("ticker")) == 9
    duplicate_id = rt.record("T8")
    assert rt.service.start_analysis("t8", "2026-10-05", duplicate_id) == (ids[-1], True)
    assert len(rt.service.running_analyses) == 9
    for _entered, release in blockers:
        release.set()
    rt.executor.shutdown(wait=True)
    assert len(rt.created) == len(rt.closed) == 9
    assert all(rt.execution(run_id)[0] == "completed" for run_id in ids)
    assert rt.service.running_analyses == {}
    assert data_cache.list_running_analyses("ticker") == []
    gc.collect()
    assert all(ref() is None for ref in rt.refs)


@pytest.mark.parametrize("failure_stage", ["setup", "stream"])
def test_failure_refunds_charge_once_and_releases_capacity(runtime, failure_stage):
    rt = runtime
    if failure_stage == "setup":
        rt.init_error = RuntimeError("test setup failure")
    else:
        def fail():
            raise RuntimeError("test stream failure")
            yield
        rt.streams["FAIL"] = fail
    run_id = rt.start("FAIL", charged=True)
    rt.executor.shutdown(wait=True)
    assert rt.execution(run_id)[0] == "failed"
    assert rt.refunds(run_id) == [token_service.COST_PER_ANALYSIS]
    with rt.sessions() as db:
        assert token_service.refund_for_failed_execution(run_id, db) is False
    assert rt.service.running_analyses == {}
    assert data_cache.get_analysis_status("ticker", run_id) is None
    assert len(rt.closed) == (0 if failure_stage == "setup" else 1)


def test_failed_uncharged_admin_run_does_not_mint_tokens(runtime):
    rt = runtime
    rt.init_error = RuntimeError("test setup failure")
    run_id = rt.start("ADMIN")
    rt.executor.shutdown(wait=True)
    assert rt.execution(run_id)[0] == "failed"
    assert rt.refunds(run_id) == []


def test_service_instances_share_process_capacity(runtime, monkeypatch, tmp_path):
    from services import analysis_executor
    rt = runtime
    monkeypatch.setattr(analysis_executor, "_executor", rt.executor)
    monkeypatch.setattr(analysis_executor, "_shutting_down", False)
    rt.service._executor = None
    other = analysis_service.AnalysisService(str(tmp_path / "other-results"))
    entered, release = rt.block("FIRST")
    rt.start("FIRST")
    assert entered.wait(5)
    run_id = rt.record("OTHER")
    other.start_analysis("OTHER", "2026-10-05", run_id)
    assert len(rt.created) == 1
    assert other.get_analysis_status(run_id)["status"] == "queued"
    release.set()
    rt.executor.shutdown(wait=True)
    assert len(rt.created) == 2
    assert other.running_analyses == rt.service.running_analyses == {}


def test_report_and_completion_callback_survive_state_cleanup(runtime):
    rt = runtime
    rt.streams["REPORT"] = lambda: iter([{**COMPLETE_REPORTS, "market_report": "Persisted analysis result", "market_score": 4}])
    completed = []
    def callback(chunk, info):
        if chunk.get("type") == "completed":
            completed.append(info["reports"]["market_report"])
    run_id = rt.start("REPORT", callback=callback)
    rt.executor.shutdown(wait=True)
    assert rt.execution(run_id)[0] == "completed"
    assert report_service.ReportService().get_reports_for_run(run_id, execution_type="ticker")["market_report"] == "Persisted analysis result"
    assert completed == ["Persisted analysis result"]
    assert rt.service.running_analyses == {}


def test_cancel_queued_run_does_not_construct_graph_and_refunds(runtime):
    rt = runtime
    entered, release = rt.block("FIRST")
    rt.start("FIRST")
    assert entered.wait(5)
    cancelled = rt.start("SECOND", charged=True)
    data_cache.set_stop_requested(cancelled)
    release.set()
    rt.executor.shutdown(wait=True)
    assert len(rt.created) == 1
    assert rt.execution(cancelled) == ("failed", "Analysis cancelled before starting")
    assert rt.refunds(cancelled) == [token_service.COST_PER_ANALYSIS]
    assert not data_cache.get_stop_requested(cancelled)
    assert rt.service.running_analyses == {}


def test_cancel_running_run_cleans_up_and_refunds(runtime):
    rt = runtime
    entered, release = rt.block("ACTIVE")
    run_id = rt.start("ACTIVE", charged=True)
    assert entered.wait(5)
    data_cache.set_stop_requested(run_id)
    release.set()
    rt.executor.shutdown(wait=True)
    assert rt.execution(run_id) == ("failed", "Analysis cancelled")
    assert rt.refunds(run_id) == [token_service.COST_PER_ANALYSIS]
    assert len(rt.closed) == 1
    assert rt.service.running_analyses == {}


def test_shutdown_cancels_waiting_jobs_without_running_them(runtime):
    rt = runtime
    entered, release = rt.block("FIRST")
    rt.start("FIRST")
    assert entered.wait(5)
    queued = rt.start("WAITING", charged=True)
    rt.executor.shutdown(wait=False, cancel_futures=True)
    assert rt.execution(queued)[0] == "failed"
    assert rt.refunds(queued) == [token_service.COST_PER_ANALYSIS]
    assert queued not in rt.service.running_analyses
    assert data_cache.get_analysis_status("ticker", queued) is None
    release.set()
    rt.executor.shutdown(wait=True)
    assert len(rt.created) == 1


def test_closed_executor_does_not_leave_phantom_run_or_charge(runtime):
    rt = runtime
    rt.executor.shutdown(wait=True)
    run_id = rt.record("LATE", charged=True)
    with pytest.raises(RuntimeError, match="shutdown"):
        rt.service.start_analysis("LATE", "2026-10-05", run_id)
    assert rt.refunds(run_id) == [token_service.COST_PER_ANALYSIS]
    assert rt.execution(run_id)[0] == "failed"
    assert rt.service.running_analyses == {}
    assert data_cache.get_analysis_status("ticker", run_id) is None


def make_api(runtime, monkeypatch):
    import app_services
    from routers import analyses, admin
    monkeypatch.setattr(app_services, "get_analysis_service", lambda: runtime.service)
    # These routers may have been imported by another test before the fixture's
    # data_layer patch, so patch the lookup where the endpoint actually uses it.
    monkeypatch.setattr(analyses, "get_data_gateway", lambda: runtime.gateway)
    app = FastAPI()
    app.include_router(analyses.router)
    app.include_router(admin.router)
    user = SimpleNamespace(id=1, email="capacity-test@example.com")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_admin_user] = lambda: user
    def get_db():
        with runtime.sessions() as db:
            yield db
    app.dependency_overrides[database.get_db] = get_db
    return TestClient(app)


def test_api_queue_full_is_503_and_refunds_rejected_charge(runtime, monkeypatch):
    rt = runtime
    executor = AnalysisExecutor(max_workers=1, max_queued=0)
    rt.service._executor = executor
    entered, release = rt.block("FIRST")
    try:
        rt.start("FIRST")
        assert entered.wait(5)
        client = make_api(rt, monkeypatch)
        response = client.post("/api/analyses/start", json={"ticker": "REJECTED"})
        assert response.status_code == 503, response.text
        assert response.headers["Retry-After"] == "60"
        with rt.sessions() as db:
            rejected = db.query(Execution).filter_by(subject_id="REJECTED").one()
            assert rejected.status == "failed"
            assert rt.refunds(rejected.id) == [token_service.COST_PER_ANALYSIS]
        assert len(rt.created) == 1
        assert len(data_cache.list_running_analyses("ticker")) == 1
        assert client.post("/api/analyses/start", json={}).status_code == 400
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_mission_control_batch_runs_automatically_with_bounded_concurrency(runtime, monkeypatch):
    from services import admin_service
    rt = runtime
    tickers = ["KKR", "CF", "MMM", "PNC", "JCI", "AHH", "AVNS", "AIP", "AMSF"]
    entered, release = rt.block(tickers[0])
    monkeypatch.setattr(admin_service, "load_mission_control_entries", lambda: [{"ticker": t} for t in tickers])
    response = make_api(rt, monkeypatch).post("/api/admin/mission-control/run", json={"tickers": tickers})
    assert response.status_code == 200, response.text
    assert entered.wait(5)
    body = response.json()
    assert len(body["triggered"]) == 9 and body["failed"] == []
    assert len(rt.created) == 1
    release.set()
    rt.executor.shutdown(wait=True)
    assert all(rt.execution(item["analysis_run_id"])[0] == "completed" for item in body["triggered"])
    assert rt.service.running_analyses == {}


def _mission_control_api(rt, monkeypatch, tickers):
    from services import admin_service
    monkeypatch.setattr(admin_service, "load_mission_control_entries", lambda: [{"ticker": t} for t in tickers])
    return make_api(rt, monkeypatch)


def _executions_for(rt, ticker):
    with rt.sessions() as db:
        return {row.id: row.status for row in db.query(Execution).filter_by(subject_id=ticker).all()}


def test_mission_control_run_reports_already_running_without_new_execution(runtime, monkeypatch):
    rt = runtime
    entered, release = rt.block("AAPL")
    client = _mission_control_api(rt, monkeypatch, ["AAPL"])
    first = client.post("/api/admin/mission-control/run", json={"tickers": ["AAPL"]}).json()
    assert entered.wait(5)
    first_id = first["triggered"][0]["analysis_run_id"]
    # The race branch would give the same response, so prove the early check answered it.
    started = []
    monkeypatch.setattr(rt.service, "start_analysis", lambda **kw: started.append(kw) or (None, False))

    second = client.post("/api/admin/mission-control/run", json={"tickers": ["AAPL"]})
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["already_running"] == [{"ticker": "AAPL", "analysis_run_id": first_id}]
    assert body["triggered"] == [] and body["failed"] == []
    assert started == []
    assert list(_executions_for(rt, "AAPL")) == [first_id]
    release.set()


def test_mission_control_run_skips_todays_full_report_unless_forced(runtime, monkeypatch):
    rt = runtime
    client = _mission_control_api(rt, monkeypatch, ["AAPL"])
    done = client.post("/api/admin/mission-control/run", json={"tickers": ["AAPL"]}).json()
    # Wait for the run to finish, then give the service a fresh executor for the next calls.
    rt.executor.shutdown(wait=True)
    assert rt.execution(done["triggered"][0]["analysis_run_id"])[0] == "completed"
    second_executor = AnalysisExecutor(max_workers=1)
    rt.service._executor = second_executor
    try:
        skipped = client.post("/api/admin/mission-control/run", json={"tickers": ["AAPL"]}).json()
        assert skipped["skipped_existing"] == ["AAPL"] and skipped["triggered"] == []
        assert len(_executions_for(rt, "AAPL")) == 1

        forced = client.post("/api/admin/mission-control/run", json={"tickers": ["AAPL"], "force": True}).json()
        assert forced["skipped_existing"] == []
        assert [item["ticker"] for item in forced["triggered"]] == ["AAPL"]
    finally:
        second_executor.shutdown(wait=True)
    assert rt.execution(forced["triggered"][0]["analysis_run_id"])[0] == "completed"


def test_mission_control_run_losing_race_deletes_only_its_own_execution(runtime, monkeypatch):
    rt = runtime
    # The rival run must appear after the endpoint's "already running" check, i.e. while
    # start_analysis runs; a row created before the POST is caught by that earlier check.
    calls = []
    def start(**kw):
        calls.append(kw["analysis_run_id"])
        return rt.record("AAPL"), True
    monkeypatch.setattr(rt.service, "start_analysis", start)
    response = _mission_control_api(rt, monkeypatch, ["AAPL"]).post(
        "/api/admin/mission-control/run", json={"tickers": ["AAPL"]})
    assert response.status_code == 200, response.text
    body = response.json()
    (own_id,) = calls
    other_id = body["already_running"][0]["analysis_run_id"]
    assert body["already_running"] == [{"ticker": "AAPL", "analysis_run_id": other_id}]
    assert other_id != own_id and body["triggered"] == []
    assert _executions_for(rt, "AAPL") == {other_id: "running"}


def test_mission_control_run_failed_start_marks_row_failed_and_allows_retry(runtime, monkeypatch):
    rt = runtime
    real_start = rt.service.start_analysis
    fail = {"on": True}
    def start(**kw):
        if fail["on"]:
            raise RuntimeError("synthetic start failure")
        return real_start(**kw)
    monkeypatch.setattr(rt.service, "start_analysis", start)
    client = _mission_control_api(rt, monkeypatch, ["AAPL"])

    body = client.post("/api/admin/mission-control/run", json={"tickers": ["AAPL"]}).json()
    assert body["failed"] == [{"ticker": "AAPL", "error": "synthetic start failure"}]
    assert body["triggered"] == []
    (failed_id, status), = _executions_for(rt, "AAPL").items()
    assert status == "failed"
    assert rt.execution(failed_id)[1] == "synthetic start failure"

    fail["on"] = False
    retry = client.post("/api/admin/mission-control/run", json={"tickers": ["AAPL"]}).json()
    assert retry["already_running"] == [] and retry["failed"] == []
    assert [item["ticker"] for item in retry["triggered"]] == ["AAPL"]
    rt.executor.shutdown(wait=True)
    assert rt.execution(retry["triggered"][0]["analysis_run_id"])[0] == "completed"


def test_graph_close_closes_owned_http_client_once():
    from ai_engine.tradingagents.graph.trading_graph import TradingAgentsGraph
    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    owned_http = Mock()
    graph._http_client = owned_http
    graph.close()
    owned_http.close.assert_called_once()


def test_graph_builds_without_any_embedding_config(monkeypatch):
    # The graph used to build five trading memories, each needing OPENAI_API_KEY, the
    # Azure endpoint/key, or a local SentenceTransformer. A Cerebras-only setup without
    # sentence-transformers failed before any analyst ran, for a memory nothing read.
    import sys
    import ai_engine.tradingagents.graph.trading_graph as trading_graph
    from ai_engine.tradingagents.default_config import DEFAULT_CONFIG

    monkeypatch.setattr(trading_graph, "require_info_service", lambda: None)
    for var in ("OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_EMBEDDING_DEPLOYMENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CEREBRAS_API_KEY", "csk-test")
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    cfg = {**DEFAULT_CONFIG, "llm_provider": "cerebras", "info_service_url": "http://info.invalid"}

    graph = trading_graph.TradingAgentsGraph(config=cfg)
    try:
        assert graph.graph is not None
    finally:
        graph.close()


@pytest.mark.parametrize("provider", ["openai", "azure"])
def test_finished_run_does_not_close_llm_client_of_concurrent_or_later_runs(monkeypatch, provider):
    # ChatOpenAI without an explicit http_client reuses langchain-openai's lru_cached
    # httpx client, so closing root_client in one run's close() killed every other run
    # with "Cannot send a request, as the client has been closed."
    import ai_engine.tradingagents.graph.trading_graph as trading_graph
    from ai_engine.llm_provider import get_llm
    from ai_engine.tradingagents.default_config import DEFAULT_CONFIG

    monkeypatch.setattr(trading_graph, "require_info_service", lambda: None)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com/")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-test-key")
    cfg = {**DEFAULT_CONFIG, "llm_provider": provider, "info_service_url": "http://info.invalid"}

    finished = trading_graph.TradingAgentsGraph(config=cfg)
    concurrent = trading_graph.TradingAgentsGraph(config=cfg)
    finished.close()

    assert finished.deep_thinking_llm.root_client.is_closed()
    assert finished.quick_thinking_llm.root_client.is_closed()
    assert not concurrent.deep_thinking_llm.root_client.is_closed()
    assert not concurrent.quick_thinking_llm.root_client.is_closed()
    # Models built elsewhere in the process (chat, watchlist) still get a live client.
    assert not get_llm("quick", cfg, request_timeout=120).root_client.is_closed()
    concurrent.close()


def test_executor_recovers_capacity_after_task_failure():
    executor = AnalysisExecutor(max_workers=1, max_queued=0)
    release, callbacks_done = threading.Event(), threading.Event()
    try:
        def fail():
            assert release.wait(5)
            raise ValueError("intentional")
        future = executor.submit(fail)
        future.add_done_callback(lambda _done: callbacks_done.set())
        with pytest.raises(AnalysisQueueFull):
            executor.submit(lambda: 0)
        release.set()
        with pytest.raises(ValueError, match="intentional"):
            future.result(timeout=5)
        assert callbacks_done.wait(5)
        assert executor.submit(lambda: 42).result(timeout=5) == 42
    finally:
        release.set()
        executor.shutdown(wait=True)


@pytest.mark.parametrize("workers, queued", [(0, 2), (1, -1)])
def test_invalid_capacity_is_rejected(workers, queued):
    with pytest.raises(ValueError):
        AnalysisExecutor(workers, queued)


@pytest.mark.parametrize("queue_setting", [None, "unlimited", ""])
def test_default_queue_accepts_large_batch_with_only_five_active(monkeypatch, queue_setting):
    from services import analysis_executor

    monkeypatch.setattr(analysis_executor, "_executor", None)
    monkeypatch.setattr(analysis_executor, "_shutting_down", False)
    monkeypatch.delenv("FLOWDECK_ANALYSIS_WORKERS", raising=False)
    if queue_setting is None:
        monkeypatch.delenv("FLOWDECK_ANALYSIS_QUEUE_SIZE", raising=False)
    else:
        monkeypatch.setenv("FLOWDECK_ANALYSIS_QUEUE_SIZE", queue_setting)
    executor = analysis_executor.get_analysis_executor()
    release, five_active = threading.Event(), threading.Event()
    lock = threading.Lock()
    active = peak = 0
    started = []

    def work(index):
        nonlocal active, peak
        with lock:
            started.append(index)
            active += 1
            peak = max(peak, active)
            if active == 5:
                five_active.set()
        try:
            assert release.wait(5)
            return index
        finally:
            with lock:
                active -= 1

    try:
        futures = [executor.submit(work, index) for index in range(100)]
        assert five_active.wait(5)
        with lock:
            assert active == len(started) == 5
        assert len(futures) == 100  # All 95 waiting jobs were accepted.
        release.set()
        assert [future.result(timeout=5) for future in futures] == list(range(100))
        assert peak == 5
    finally:
        release.set()
        executor.shutdown(wait=True)


def test_empty_graph_fails_refunds_and_preserves_terminal_status(runtime):
    rt = runtime
    rt.streams["EMPTY"] = lambda: iter([{}])
    run_id = rt.start("EMPTY", charged=True)
    rt.executor.shutdown(wait=True)
    assert rt.execution(run_id)[0] == "failed"
    assert rt.refunds(run_id) == [token_service.COST_PER_ANALYSIS]
    assert rt.service.get_analysis_status(run_id)["status"] == "error"


def test_report_persistence_failure_cannot_complete_a_paid_analysis(runtime, monkeypatch):
    rt = runtime
    monkeypatch.setattr(analysis_service, 'save_report', lambda *a, **kw: None)
    run_id = rt.start("UNSAVED", charged=True)
    rt.executor.shutdown(wait=True)
    assert rt.execution(run_id)[0] == "failed"
    assert rt.refunds(run_id) == [token_service.COST_PER_ANALYSIS]


def test_durable_deduplication_across_service_instances(runtime, tmp_path):
    rt = runtime
    entered, release = rt.block("SHARED")
    first = rt.start("SHARED")
    assert entered.wait(5)
    second = analysis_service.AnalysisService(str(tmp_path / "second"), executor=rt.executor)
    assert second.start_analysis("SHARED", "2026-10-05", rt.record("SHARED")) == (first, True)
    release.set()


# --- POST /api/analyses/start: what gets charged (T-97) ---

def _balance(rt, user_id=1):
    with rt.sessions() as db:
        return token_service.get_balance_from_ledger(user_id, db)


def _usage_rows(rt):
    with rt.sessions() as db:
        return db.query(Usage).count()


def _executions(rt, ticker):
    with rt.sessions() as db:
        return db.query(Execution).filter_by(subject_id=ticker).count()


def test_start_unknown_ticker_is_404_and_charges_nothing(runtime, monkeypatch):
    rt = runtime
    rt.gateway.get_quote = lambda ticker: None if ticker == "ZZZZ" else {}
    usage_before = _usage_rows(rt)
    r = make_api(rt, monkeypatch).post("/api/analyses/start", json={"ticker": "ZZZZ"})
    assert r.status_code == 404, r.text
    assert _executions(rt, "ZZZZ") == 0
    assert _usage_rows(rt) == usage_before


def test_start_with_too_few_tokens_is_402_and_creates_no_run(runtime, monkeypatch):
    rt = runtime
    with rt.sessions() as db:
        token_service.record_transaction(1, -(10000 - token_service.COST_PER_ANALYSIS + 1), "admin_adjustment", db)
    assert _balance(rt) == token_service.COST_PER_ANALYSIS - 1
    r = make_api(rt, monkeypatch).post("/api/analyses/start", json={"ticker": "AAPL"})
    assert r.status_code == 402, r.text
    assert _executions(rt, "AAPL") == 0
    assert _balance(rt) == token_service.COST_PER_ANALYSIS - 1


def test_start_while_same_run_is_going_returns_it_and_charges_once(runtime, monkeypatch):
    rt = runtime
    entered, release = rt.block("DUP")
    client = make_api(rt, monkeypatch)
    before = _balance(rt)
    # A fixed date would now answer 422 (analysis_date must be today).
    body = {"ticker": "DUP", "analysis_date": datetime.now(timezone.utc).date().isoformat()}
    try:
        first = client.post("/api/analyses/start", json=body)
        assert first.status_code == 200, first.text
        assert first.json()["existing"] is False
        assert entered.wait(5)
        second = client.post("/api/analyses/start", json=body)
        assert second.status_code == 200, second.text
        assert second.json()["existing"] is True
        assert second.json()["analysis_run_id"] == first.json()["analysis_run_id"]
        assert _balance(rt) == before - token_service.COST_PER_ANALYSIS
        assert _executions(rt, "DUP") == 1
    finally:
        release.set()


def test_start_that_loses_the_race_deletes_new_run_and_refunds_once(runtime, monkeypatch):
    # get_running_analysis_run_id saw nothing, but start_analysis found a run
    # started in between (or in another worker): the fresh charge must be undone.
    rt = runtime
    other_id = rt.record("OTHER")
    monkeypatch.setattr(rt.service, "start_analysis", lambda **kw: (other_id, True))
    before = _balance(rt)
    r = make_api(rt, monkeypatch).post("/api/analyses/start", json={"ticker": "RACE"})
    assert r.status_code == 200, r.text
    assert r.json()["existing"] is True
    assert r.json()["analysis_run_id"] == other_id
    with rt.sessions() as db:
        charge = db.query(Usage).filter_by(transaction_type="analysis_cost").one()
        new_id = charge.related_entity_id
    assert new_id != other_id
    assert _executions(rt, "RACE") == 0
    assert rt.refunds(new_id) == [token_service.COST_PER_ANALYSIS]
    assert _balance(rt) == before


# --- POST /api/analyses/start: unexpected failures (T-147) ---

def test_unexpected_start_failure_is_fixed_500_and_refunds_charge(runtime, monkeypatch):
    # requests' timeout text names the internal info-service host; it must stay in logs.
    rt = runtime
    leak = "HTTPConnectionPool(host='info-service.internal', port=8000): Read timed out"
    def boom(**kw):
        raise RuntimeError(leak)
    monkeypatch.setattr(rt.service, "start_analysis", boom)
    before = _balance(rt)
    r = make_api(rt, monkeypatch).post("/api/analyses/start", json={"ticker": "BOOM"})
    assert r.status_code == 500, r.text
    assert r.json()["detail"] == "Failed to start analysis"
    assert "internal" not in r.text and "HTTPConnectionPool" not in r.text and "timed out" not in r.text
    with rt.sessions() as db:
        run = db.query(Execution).filter_by(subject_id="BOOM").one()
        run_id, status = run.id, run.status
    assert status == "failed"
    assert _balance(rt) == before
    assert rt.refunds(run_id) == [token_service.COST_PER_ANALYSIS]


def test_quote_lookup_failure_is_fixed_error_and_charges_nothing(runtime, monkeypatch):
    rt = runtime
    def timeout(_ticker):
        raise TimeoutError("info-service.internal")
    rt.gateway.get_quote = timeout
    usage_before = _usage_rows(rt)
    r = make_api(rt, monkeypatch).post("/api/analyses/start", json={"ticker": "SLOW"})
    assert r.status_code in (500, 503), r.text
    assert r.json()["detail"] == "Failed to start analysis"
    assert "internal" not in r.text
    assert _executions(rt, "SLOW") == 0
    assert _usage_rows(rt) == usage_before


def _status_snapshot(info):
    transitions = [
        (a["agent"], a["status"], a["summary"])
        for a in info.get("live_activities", [])
        if a.get("kind") == "status" and a.get("agent")
    ]
    return dict(info["agent_statuses"]), list(info["current_agents"]), transitions


@pytest.mark.parametrize("analysts, report_order", [
    (["market"], ["market_report"]),
    (["market", "social", "technical"], ["market_report", "sentiment_report", "technical_report"]),
])
def test_one_and_many_analysts_start_together_and_hand_off_to_research_manager(runtime, analysts, report_order):
    # Pins the agent statuses the UI sees. Every analyst starts at once (the graph
    # always runs them in parallel), and only the last selected analyst's report
    # hands off to the Research Manager.
    rt = runtime
    run_id = rt.record("PAR")
    snapshots = []

    def stream():
        info = rt.service.running_analyses[run_id]
        snapshots.append(_status_snapshot(info))
        for key in report_order:
            yield {key: f"Synthetic {key}"}
            snapshots.append(_status_snapshot(info))
        yield dict(COMPLETE_REPORTS)

    rt.streams["PAR"] = stream
    rt.service.start_analysis("PAR", "2026-10-05", run_id, analysts=analysts)
    rt.executor.shutdown(wait=True)
    assert rt.execution(run_id)[0] == "completed"

    names = [analysis_service.AGENT_NAMES[a] for a in analysts]
    downstream = ["Bull Researcher", "Bear Researcher", "Neutral Researcher", "Research Manager"]
    statuses, current, transitions = snapshots[0]
    assert current == names
    assert all(statuses[n] == "in_progress" for n in names)
    assert all(statuses[n] == "pending" for n in downstream + ["Trader"])
    assert transitions == [(n, "in_progress", f"{n} started") for n in names]

    # Before the last selected analyst reports, nothing downstream has started.
    for statuses, current, transitions in snapshots[1:-1]:
        assert "Research Manager" not in current
        assert statuses["Research Manager"] == "pending"
        assert not any(t[0] == "Research Manager" for t in transitions)

    statuses, current, transitions = snapshots[-1]
    assert all(statuses[n] == "completed" for n in names)
    assert all(statuses[n] == "in_progress" for n in downstream)
    assert current == downstream
    assert [t for t in transitions if t[0] in downstream] == [
        ("Research Manager", "in_progress", "Research Manager started synthesizing the analyst reports"),
        ("Bull Researcher", "in_progress", "Bull Researcher started the investment debate"),
        ("Bear Researcher", "in_progress", "Bear Researcher started the investment debate"),
        ("Neutral Researcher", "in_progress", "Neutral Researcher started the investment debate"),
        ("Research Manager", "in_progress", "Research Manager started moderating the investment debate"),
    ]
