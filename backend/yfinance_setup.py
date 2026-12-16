"""Replace yfinance's on-disk SQLite caches with in-memory ones (T-485).

Why: yfinance 0.2.63 keeps its timezone, cookie and ISIN caches in SQLite files
under ~/.cache/py-yfinance (tkr-tz.db, cookies.db, isin-tkr.db) through peewee,
and peewee opens a separate connection for every thread that touches them and
never closes it. Our ThreadPoolExecutors and asyncio.to_thread keep starting new
threads, so the production backend piled up ~850 handles on tkr-tz.db and
tkr-tz.db-wal in 4.5 days, hit the 1024 open-file limit, and then every SQLite
open in the process (flowdeck.db included) failed with "unable to open database
file" -- payments, refunds and market data stopped until a restart.

yfinance has no switch to turn those caches off (set_tz_cache_location only moves
the files; the per-thread connections stay), but every caller reaches them
through cache.get_tz_cache() / get_cookie_cache() / get_isin_cache(), which return
the object held on the matching *CacheManager class. Putting our own dict-backed
objects there means no file is ever opened. The cost is small: a timezone or ISIN
lookup is redone once per ticker after a restart, and the Yahoo cookie is fetched
again once per restart.

install() must run before yfinance first uses a cache, so it is called from
main.py and from data_layer/vendors/y_finance.py at import time. It is
idempotent.
"""

from __future__ import annotations

import datetime as _dt
import threading
from typing import Any, Dict, Optional, Tuple

_install_lock = threading.Lock()


class _MemoryKV:
    """Thread-safe stand-in for yfinance's _TzCache / _ISINCache (lookup/store by key)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {}

    def lookup(self, key: str) -> Optional[Any]:
        with self._lock:
            return self._data.get(key)

    def store(self, key: str, value: Any) -> None:
        # yfinance stores None to mean "forget this key" (e.g. an invalid timezone).
        with self._lock:
            if value is None:
                self._data.pop(key, None)
            else:
                self._data[key] = value

    @property
    def tz_db(self) -> None:
        return None


class _MemoryCookieCache:
    """Stand-in for yfinance's _CookieCache: lookup returns {'cookie', 'age'} like the original."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: Dict[str, Tuple[Any, _dt.datetime]] = {}

    def lookup(self, strategy: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._data.get(strategy)
        if entry is None:
            return None
        cookie, fetched_at = entry
        return {"cookie": cookie, "age": _dt.datetime.now() - fetched_at}

    def store(self, strategy: str, cookie: Any) -> None:
        with self._lock:
            if cookie is None:
                self._data.pop(strategy, None)
            else:
                self._data[strategy] = (cookie, _dt.datetime.now())

    @property
    def Cookie_db(self) -> None:
        return None


def install() -> None:
    """Point yfinance's tz, cookie and ISIN caches at in-memory dicts (once)."""
    from yfinance import cache as yf_cache

    with _install_lock:
        if not isinstance(yf_cache._TzCacheManager._tz_cache, _MemoryKV):
            yf_cache._TzCacheManager._tz_cache = _MemoryKV()
        if not isinstance(yf_cache._CookieCacheManager._Cookie_cache, _MemoryCookieCache):
            yf_cache._CookieCacheManager._Cookie_cache = _MemoryCookieCache()
        if not isinstance(yf_cache._ISINCacheManager._isin_cache, _MemoryKV):
            yf_cache._ISINCacheManager._isin_cache = _MemoryKV()


install()
