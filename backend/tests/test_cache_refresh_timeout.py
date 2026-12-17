"""The market cache refresh time limit must work off the main thread.

APScheduler runs jobs on worker threads, where the old SIGALRM limit was never
armed, so one hung refresh blocked that job until a restart.
"""

import logging
import threading
import time

from services import cache_refresh
from services.cache_refresh import run_refresh_with_timeout


def _call_in_thread(fn):
    """Run fn on a non-main thread and return how long it took."""
    elapsed = {}

    def _target():
        started = time.monotonic()
        fn()
        elapsed["s"] = time.monotonic() - started

    t = threading.Thread(target=_target)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "refresh runner did not return"
    return elapsed["s"]


def test_hung_refresh_times_out_skips_overlap_and_recovers(caplog):
    caplog.set_level(logging.INFO, logger="services.cache_refresh")
    release = threading.Event()
    calls = []

    def _blocking_refresh():
        calls.append("blocking")
        release.wait(10)

    try:
        took = _call_in_thread(
            lambda: run_refresh_with_timeout("test_job", _blocking_refresh, 0.05)
        )
        assert took < 1.0
        assert any("timed out" in r.getMessage() for r in caplog.records)

        caplog.clear()
        _call_in_thread(lambda: run_refresh_with_timeout("test_job", _blocking_refresh, 0.05))
        assert calls == ["blocking"]
        assert any("skipped" in r.getMessage() for r in caplog.records)
    finally:
        release.set()

    # Let the abandoned call finish, then a new run must go through.
    cache_refresh._running["test_job"].result(timeout=5)
    ran = threading.Event()
    caplog.clear()
    _call_in_thread(lambda: run_refresh_with_timeout("test_job", ran.set, 1.0))
    assert ran.is_set()
    assert any("Completed" in r.getMessage() for r in caplog.records)


def test_failing_refresh_is_logged_not_raised(caplog):
    def _boom():
        raise RuntimeError("yahoo down")

    _call_in_thread(lambda: run_refresh_with_timeout("boom_job", _boom, 1.0))
    assert any("failed" in r.getMessage() for r in caplog.records)
