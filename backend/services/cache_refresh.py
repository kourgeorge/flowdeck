"""Run market cache refreshes with a time limit that actually fires.

The old runner used SIGALRM, which only works on the main thread. APScheduler
runs jobs on worker threads, so the alarm was never armed; with max_instances=1
one hung refresh (a Yahoo call that never answers) made every later run of that
job skip, and the cache stayed stale until a restart.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Callable

logger = logging.getLogger(__name__)

# Refresh still running per job name. A timed-out refresh keeps its thread (Python
# can't kill it), so a new run for the same job is skipped until it finishes;
# otherwise each 5-minute tick would pile another stuck thread on the same call.
_running: dict[str, Future] = {}
_running_lock = threading.Lock()


def run_refresh_with_timeout(name: str, refresh_fn: Callable[[], object], timeout_seconds: float) -> None:
    """Run ``refresh_fn`` on its own thread and stop waiting after ``timeout_seconds``.

    Never raises: failures and timeouts are logged so the scheduler slot is
    always freed.
    """
    with _running_lock:
        previous = _running.get(name)
        if previous is not None and not previous.done():
            logger.warning(
                "Market cache refresh (%s) skipped: previous run is still going", name
            )
            return
        # No `with` block: leaving it calls shutdown(wait=True), which would wait
        # for the hung call and hold the slot again (same as _invoke_with_timeout
        # in ai_engine/briefing_agent/agents.py).
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"cache-refresh-{name}")
        future = executor.submit(refresh_fn)
        _running[name] = future

    started_at = time.monotonic()
    try:
        logger.info("Starting market cache refresh: %s", name)
        future.result(timeout=timeout_seconds)
        logger.info(
            "Completed market cache refresh: %s in %.2fs", name, time.monotonic() - started_at
        )
    except FuturesTimeoutError:
        logger.error(
            "Market cache refresh (%s) timed out after %ss; leaving it running in the background",
            name,
            timeout_seconds,
        )
    except Exception:
        logger.exception("Market cache refresh (%s) failed", name)
    finally:
        executor.shutdown(wait=False)
