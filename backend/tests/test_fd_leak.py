"""Short-lived threads must not leave open file handles behind (T-485).

Production hit its 1024 open-file limit after ~4.5 days: yfinance's tz/cookie
SQLite caches and our data cache each opened one connection per thread and never
closed it, so every ThreadPoolExecutor / asyncio.to_thread worker leaked handles.
"""

import os
import threading

import pytest

import yfinance_setup  # noqa: F401  -- the same start-up hook main.py runs
import yfinance as yf
from yfinance import cache as yf_cache

from services import data_cache


def _fd_dir():
    for d in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(d):
            return d
    return None


def _open_fd_count(fd_dir):
    return len(os.listdir(fd_dir))


@pytest.mark.skipif(_fd_dir() is None, reason="needs /proc/self/fd or /dev/fd (Linux or macOS)")
def test_short_lived_threads_do_not_leak_file_handles(tmp_path, monkeypatch):
    fd_dir = _fd_dir()

    # Keep yfinance's on-disk caches (if anything still used them) and the data
    # cache in tmp_path, never in ~/.cache or backend/data_cache.sqlite.
    yf.set_tz_cache_location(str(tmp_path / "yf"))
    monkeypatch.setattr(
        data_cache,
        "_store",
        data_cache._SQLiteTTLStore(path=str(tmp_path / "data_cache.sqlite"), maxsize=1000),
    )
    # No network: the tz lookup misses the cache once per ticker and would fetch.
    monkeypatch.setattr(yf.Ticker, "_fetch_ticker_tz", lambda self, timeout: "America/New_York")

    errors = []

    def work(i):
        try:
            key = f"fd_leak:{i % 7}"
            data_cache.get_cached(key, 60, lambda: {"i": i})
            data_cache._store.set(f"fd_leak_w:{i}", {"i": i}, 60)
            assert data_cache._store.get(f"fd_leak_w:{i}") == {"i": i}

            t = yf.Ticker(f"T{i % 5}")
            assert t._get_ticker_tz(timeout=1) == "America/New_York"
            cookies = yf_cache.get_cookie_cache()
            cookies.store("curlCffi", {"example.com": {}})
            assert cookies.lookup("curlCffi")["cookie"] == {"example.com": {}}
        except BaseException as exc:  # surfaced in the main thread below
            errors.append(exc)

    # Warm-up: first-time opens (the shared data cache connection, imports) are
    # fine; only growth per thread is a leak.
    for i in range(3):
        th = threading.Thread(target=work, args=(i,))
        th.start()
        th.join()
    assert not errors, errors
    before = _open_fd_count(fd_dir)

    for i in range(200):
        th = threading.Thread(target=work, args=(i,))
        th.start()
        th.join()
    assert not errors, errors

    after = _open_fd_count(fd_dir)
    assert after - before < 10, f"open files grew from {before} to {after} over 200 threads"
