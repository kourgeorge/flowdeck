"""
Generic TTL cache and running process status in a single SQLite file.

Supports per-key TTL cache (quotes, company info, etc.) and analysis/process status
(type + run_id) so data persists and is shared across workers. Thread-safe.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Generic, List, Optional, Tuple, TypeVar, Union

T = TypeVar("T")
_MISSING = object()

# Above the 28s batch-download guard (data_layer/vendors/quote.py) and the 30s
# HTTP ceiling (yf_session.py) so it never fires in normal operation -- it only
# catches a leader that is truly wedged (e.g. stuck in a retry loop outside
# those guards).
_FOLLOWER_WAIT_TIMEOUT_SEC = 35.0


class _InflightTimeout(Exception):
    """A follower gave up waiting on a single-flight leader that never resolved."""


def _cache_dumps(obj: Any) -> str:
    """JSON encode cache values; support datetime/date for API responses."""
    if obj is None:
        return "null"

    class _Encoder(json.JSONEncoder):
        def default(self, o: Any) -> Any:
            if isinstance(o, (datetime, date)):
                return o.isoformat()
            return json.JSONEncoder.default(self, o)

    return json.dumps(obj, cls=_Encoder)


class _TTLStore:
    """In-memory store with per-key TTL. LRU eviction when maxsize is reached."""

    def __init__(self, maxsize: int):
        self._maxsize = maxsize
        self._data: dict[str, Tuple[T, float]] = {}  # key -> (value, expires_at)
        self._order: list[str] = []  # LRU order
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[T]:
        with self._lock:
            if key not in self._data:
                return None
            value, expires_at = self._data[key]
            if time.monotonic() >= expires_at:
                del self._data[key]
                self._order.remove(key)
                return None
            self._order.remove(key)
            self._order.append(key)
            return value

    def set(self, key: str, value: T, ttl_seconds: float) -> None:
        expires_at = time.monotonic() + ttl_seconds
        with self._lock:
            if key in self._data:
                self._order.remove(key)
            elif len(self._data) >= self._maxsize and self._order:
                oldest = self._order.pop(0)
                del self._data[oldest]
            self._data[key] = (value, expires_at)
            self._order.append(key)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._order.clear()


class _SQLiteTTLStore:
    """SQLite-backed TTL store and analysis status. One shared connection, used only under self._lock.

    It used to open one connection per thread (threading.local) and never close it, so
    every short-lived worker thread (ThreadPoolExecutor, asyncio.to_thread) left two
    handles behind on data_cache.sqlite and its -wal file. Together with yfinance's
    own leak that took production to its 1024 open-file limit (T-485). Every method
    already holds self._lock for the whole query, so one connection costs no
    concurrency, and check_same_thread=False lets any thread use it.
    """

    _DATA_CACHE_TABLE = "data_cache"
    _ANALYSIS_STATUS_TABLE = "analysis_status"

    def __init__(self, path: str, maxsize: int):
        self._path = path
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None

    def _connection(self) -> sqlite3.Connection:
        """Return the shared connection, opening it on first use. Caller must hold self._lock."""
        conn = self._conn
        if conn is None:
            parent = Path(self._path).parent
            if parent:
                parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._path, timeout=30.0, isolation_level=None, check_same_thread=False)
            # WAL lets readers proceed while a writer commits, which matters because
            # the startup refresh jobs and live requests share this cache file.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._ensure_tables(conn)
            self._conn = conn
        return conn

    def _ensure_tables(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self._DATA_CACHE_TABLE} (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self._ANALYSIS_STATUS_TABLE} (
                type TEXT NOT NULL,
                run_id INTEGER NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (type, run_id)
            )
            """
        )
        conn.commit()

    def get(self, key: str) -> Optional[T]:
        with self._lock:
            conn = self._connection()
            row = conn.execute(
                f"SELECT value, expires_at FROM {self._DATA_CACHE_TABLE} WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            value_json, expires_at = row
            if time.time() >= expires_at:
                return None
            return json.loads(value_json)

    def get_raw(self, key: str) -> Optional[T]:
        """Return cached value if present, ignoring TTL. For fallback when primary fetch fails."""
        with self._lock:
            conn = self._connection()
            row = conn.execute(
                f"SELECT value FROM {self._DATA_CACHE_TABLE} WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row[0])

    def set(self, key: str, value: T, ttl_seconds: float) -> None:
        with self._lock:
            conn = self._connection()
            expires_at = time.time() + ttl_seconds
            value_json = _cache_dumps(value)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"""
                    INSERT OR REPLACE INTO {self._DATA_CACHE_TABLE} (key, value, expires_at)
                    VALUES (?, ?, ?)
                    """,
                    (key, value_json, expires_at),
                )
                conn.execute(
                    f"DELETE FROM {self._DATA_CACHE_TABLE} WHERE expires_at <= ?",
                    (time.time(),),
                )
                conn.execute(
                    f"""
                    DELETE FROM {self._DATA_CACHE_TABLE}
                    WHERE key IN (
                        SELECT key FROM {self._DATA_CACHE_TABLE}
                        ORDER BY expires_at ASC
                        LIMIT MAX(0, (SELECT count(*) FROM {self._DATA_CACHE_TABLE}) - ?)
                    )
                    """,
                    (self._maxsize,),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def clear(self) -> None:
        with self._lock:
            conn = self._connection()
            conn.execute(f"DELETE FROM {self._DATA_CACHE_TABLE}")
            conn.commit()

    def get_analysis_status(self, type_name: str, run_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connection()
            row = conn.execute(
                f"SELECT payload FROM {self._ANALYSIS_STATUS_TABLE} WHERE type = ? AND run_id = ?",
                (type_name, run_id),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row[0])

    def set_analysis_status(self, type_name: str, run_id: int, data: Dict[str, Any]) -> None:
        with self._lock:
            conn = self._connection()
            payload = _cache_dumps(data)
            conn.execute(
                f"""
                INSERT OR REPLACE INTO {self._ANALYSIS_STATUS_TABLE} (type, run_id, payload)
                VALUES (?, ?, ?)
                """,
                (type_name, run_id, payload),
            )
            conn.commit()

    def delete_analysis_status(self, type_name: str, run_id: int) -> None:
        with self._lock:
            conn = self._connection()
            conn.execute(
                f"DELETE FROM {self._ANALYSIS_STATUS_TABLE} WHERE type = ? AND run_id = ?",
                (type_name, run_id),
            )
            conn.commit()

    def get_running_analysis_run_id_for_ticker(self, type_name: str, ticker: str) -> Optional[int]:
        """Return analysis_run_id for a running analysis of this ticker, or None.
        When multiple runs exist for the same ticker, returns the latest (highest run_id) so the result is deterministic on refresh.
        """
        with self._lock:
            conn = self._connection()
            rows = conn.execute(
                f"SELECT run_id, payload FROM {self._ANALYSIS_STATUS_TABLE} WHERE type = ? ORDER BY run_id DESC",
                (type_name,),
            ).fetchall()
            ticker_upper = ticker.upper()
            for run_id, payload_json in rows:
                data = json.loads(payload_json)
                if data.get("status") in ("queued", "running") and (data.get("ticker") or "").upper() == ticker_upper:
                    return run_id
            return None

    def list_running_analyses(self, type_name: str) -> List[Dict[str, Any]]:
        """Return all running status rows for this type. Each dict has run_id plus payload fields."""
        with self._lock:
            conn = self._connection()
            rows = conn.execute(
                f"SELECT run_id, payload FROM {self._ANALYSIS_STATUS_TABLE} WHERE type = ?",
                (type_name,),
            ).fetchall()
            result: List[Dict[str, Any]] = []
            for run_id, payload_json in rows:
                data = json.loads(payload_json)
                if data.get("status") not in ("queued", "running"):
                    continue
                out = dict(data)
                out["analysis_run_id"] = run_id
                result.append(out)
            return result

    _STOP_REQUEST_TYPE = "stop_request"

    def set_stop_requested(self, run_id: int) -> None:
        """Record that this run_id was requested to stop (so the analysis thread can exit)."""
        with self._lock:
            conn = self._connection()
            conn.execute(
                f"""
                INSERT OR REPLACE INTO {self._ANALYSIS_STATUS_TABLE} (type, run_id, payload)
                VALUES (?, ?, ?)
                """,
                (self._STOP_REQUEST_TYPE, run_id, "{}"),
            )
            conn.commit()

    def get_stop_requested(self, run_id: int) -> bool:
        """Return True if stop was requested for this run_id."""
        with self._lock:
            conn = self._connection()
            row = conn.execute(
                f"SELECT 1 FROM {self._ANALYSIS_STATUS_TABLE} WHERE type = ? AND run_id = ?",
                (self._STOP_REQUEST_TYPE, run_id),
            ).fetchone()
            return row is not None

    def clear_stop_requested(self, run_id: int) -> None:
        """Clear the stop request for this run_id (e.g. after analysis has exited)."""
        with self._lock:
            conn = self._connection()
            conn.execute(
                f"DELETE FROM {self._ANALYSIS_STATUS_TABLE} WHERE type = ? AND run_id = ?",
                (self._STOP_REQUEST_TYPE, run_id),
            )
            conn.commit()


_store: Optional[Union[_TTLStore, _SQLiteTTLStore]] = None


class _InflightCall(Generic[T]):
    """Represents one in-flight cache fill that other callers can wait on."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._value: Union[T, object] = _MISSING
        self._error: Optional[BaseException] = None
        self._from_cache = False

    def resolve(self, value: Union[T, object], from_cache: bool = False) -> None:
        self._value = value
        self._from_cache = from_cache
        self._event.set()

    def reject(self, error: BaseException) -> None:
        self._error = error
        self._event.set()

    def wait(self, timeout: Optional[float] = None) -> Tuple[Union[T, object], bool]:
        if not self._event.wait(timeout):
            raise _InflightTimeout()
        if self._error is not None:
            raise self._error
        return self._value, self._from_cache


_inflight_lock = threading.Lock()
_inflight_calls: Dict[str, _InflightCall[Any]] = {}


def _begin_inflight(key: str) -> Tuple[_InflightCall[Any], bool]:
    """Return (call, is_leader) for this key's single-flight group."""
    with _inflight_lock:
        existing = _inflight_calls.get(key)
        if existing is not None:
            return existing, False
        call: _InflightCall[Any] = _InflightCall()
        _inflight_calls[key] = call
        return call, True


def _finish_inflight_success(
    key: str,
    call: _InflightCall[Any],
    value: Any,
    *,
    from_cache: bool = False,
) -> None:
    with _inflight_lock:
        if _inflight_calls.get(key) is call:
            del _inflight_calls[key]
    call.resolve(value, from_cache=from_cache)


def _finish_inflight_error(key: str, call: _InflightCall[Any], error: BaseException) -> None:
    with _inflight_lock:
        if _inflight_calls.get(key) is call:
            del _inflight_calls[key]
    call.reject(error)


def _abandon_inflight(key: str, call: _InflightCall[Any]) -> None:
    """Evict a wedged single-flight entry so later callers don't also wait on it.

    Safe even if the wedged leader eventually does return: its own
    _finish_inflight_* call becomes a no-op on the dict (the identity check
    fails once a new call has taken the key), and it only resolves an event
    this follower has already given up on.
    """
    with _inflight_lock:
        if _inflight_calls.get(key) is call:
            del _inflight_calls[key]


def _get_store() -> Union[_TTLStore, _SQLiteTTLStore]:
    """Get or create the shared store."""
    global _store
    if _store is None:
        from config import DATA_CACHE_MAX_SIZE, DATA_CACHE_PATH
        _store = _SQLiteTTLStore(path=DATA_CACHE_PATH, maxsize=DATA_CACHE_MAX_SIZE)
    return _store


def ensure_data_cache() -> None:
    """Initialize the shared SQLite store if needed. Call at app startup so analysis status is visible to all workers."""
    _get_store()


def get_cached_raw(key: str) -> Optional[T]:
    """Return cached value if present, ignoring TTL. For fallback when fetch fails."""
    from config import DATA_CACHE_ENABLED
    if not DATA_CACHE_ENABLED:
        return None
    store = _get_store()
    if hasattr(store, "get_raw"):
        return store.get_raw(key)
    return None


def get_cached(
    key: str,
    ttl_seconds: float,
    fetch_fn: Callable[[], T],
) -> T:
    """
    Return cached value if present and not expired; otherwise call fetch_fn, store, and return.

    Args:
        key: Cache key string.
        ttl_seconds: TTL in seconds for this entry.
        fetch_fn: Callable that returns the value on cache miss.

    Returns:
        The cached or freshly fetched value.
    """
    value, _ = get_cached_with_origin(key, ttl_seconds, fetch_fn)
    return value


def get_cached_with_origin(
    key: str,
    ttl_seconds: float,
    fetch_fn: Callable[[], T],
) -> Tuple[T, bool]:
    """
    Like get_cached but returns (value, from_cache).
    from_cache is True if the value was served from cache, False if fetch_fn was called.
    """
    from config import DATA_CACHE_ENABLED

    if not DATA_CACHE_ENABLED:
        return (fetch_fn(), False)

    store = _get_store()
    cached = store.get(key)
    if cached is not None:
        return (cached, True)

    call, is_leader = _begin_inflight(key)
    if not is_leader:
        try:
            value, from_cache = call.wait(_FOLLOWER_WAIT_TIMEOUT_SEC)
            return (value, from_cache)
        except _InflightTimeout:
            # The leader is wedged. Don't wait on it forever -- abandon the
            # entry and fetch directly so this caller still gets a value.
            _abandon_inflight(key, call)

    try:
        # Second-chance read: another thread/process may have filled the cache
        # after our initial miss but before we became the single-flight leader.
        cached = store.get(key)
        if cached is not None:
            _finish_inflight_success(key, call, cached, from_cache=True)
            return (cached, True)

        value = fetch_fn()
        store.set(key, value, ttl_seconds)
        _finish_inflight_success(key, call, value, from_cache=False)
        return (value, False)
    except BaseException as exc:
        _finish_inflight_error(key, call, exc)
        raise


def refresh_cached(
    key: str,
    ttl_seconds: float,
    fetch_fn: Callable[[], T],
) -> T:
    """
    Always run fetch_fn, store the result in cache with the given TTL, and return it.
    Use for periodic cache warming so data is fresh before the next request.
    """
    from config import DATA_CACHE_ENABLED

    value = fetch_fn()
    if DATA_CACHE_ENABLED:
        store = _get_store()
        store.set(key, value, ttl_seconds)
    return value


def get_cached_batch(
    key_ttl_pairs: List[Tuple[str, float]],
    batch_fetch_fn: Callable[[List[str]], Dict[str, T]],
) -> Dict[str, T]:
    """
    Get multiple values from cache; on miss, call batch_fetch_fn(missing_keys) and cache results.

    Args:
        key_ttl_pairs: List of (cache_key, ttl_seconds).
        batch_fetch_fn: Called with list of keys that missed; returns dict key -> value.

    Returns:
        Dict key -> value (from cache or batch fetch).
    """
    from config import DATA_CACHE_ENABLED

    if not DATA_CACHE_ENABLED:
        keys = [k for k, _ in key_ttl_pairs]
        return batch_fetch_fn(keys)

    store = _get_store()
    ttl_by_key = {k: ttl for k, ttl in key_ttl_pairs}
    result: Dict[str, T] = {}
    missing: List[str] = []
    for key, ttl in key_ttl_pairs:
        val = store.get(key)
        if val is not None:
            result[key] = val
        else:
            missing.append(key)
    if missing:
        inflight_by_key: Dict[str, Tuple[_InflightCall[Any], bool]] = {
            key: _begin_inflight(key) for key in missing
        }

        # Every key we lead stays in `held` until it is resolved. If anything
        # below raises (e.g. SQLite "database is locked" on the re-read, or the
        # batch fetch itself), each held key must be released; otherwise the
        # next request for it waits the full follower timeout and gets nothing.
        held: Dict[str, _InflightCall[Any]] = {
            key: call for key, (call, is_leader) in inflight_by_key.items() if is_leader
        }
        try:
            leaders_to_fetch: List[str] = []
            for key, call in list(held.items()):
                cached = store.get(key)
                if cached is not None:
                    result[key] = cached
                    del held[key]
                    _finish_inflight_success(key, call, cached, from_cache=True)
                else:
                    leaders_to_fetch.append(key)

            if leaders_to_fetch:
                fetched = batch_fetch_fn(leaders_to_fetch)
                for key in leaders_to_fetch:
                    call = held[key]
                    if key not in fetched:
                        del held[key]
                        _finish_inflight_success(key, call, _MISSING, from_cache=False)
                        continue

                    value = fetched[key]
                    result[key] = value
                    if value is not None:
                        store.set(key, value, ttl_by_key[key])
                    del held[key]
                    _finish_inflight_success(key, call, value, from_cache=False)
        except BaseException as exc:
            for key, call in held.items():
                _finish_inflight_error(key, call, exc)
            raise

        for key, (call, is_leader) in inflight_by_key.items():
            if is_leader:
                continue
            try:
                value, _from_cache = call.wait(_FOLLOWER_WAIT_TIMEOUT_SEC)
                if value is not _MISSING:
                    result[key] = value
            except _InflightTimeout:
                # Leader is wedged. Omit this key rather than block the whole
                # batch or duplicate-fetch it -- callers already handle
                # missing keys (e.g. quote.py's `missing = [...]` check).
                _abandon_inflight(key, call)
    return result


def clear_cache() -> None:
    """Clear all TTL cache entries. Useful for testing. Does not clear analysis_status."""
    global _store
    if _store is not None:
        _store.clear()
    with _inflight_lock:
        _inflight_calls.clear()


def get_analysis_status(type_name: str, run_id: int) -> Optional[Dict[str, Any]]:
    """Get status of a running process by type and run_id. Returns None if not found."""
    store = _get_store()
    if isinstance(store, _SQLiteTTLStore):
        return store.get_analysis_status(type_name, run_id)
    return None


def set_analysis_status(type_name: str, run_id: int, data: Dict[str, Any]) -> None:
    """Upsert status for a running process (e.g. type='ticker', run_id=analysis_run_id)."""
    store = _get_store()
    if isinstance(store, _SQLiteTTLStore):
        store.set_analysis_status(type_name, run_id, data)


def delete_analysis_status(type_name: str, run_id: int) -> None:
    """Remove status when process completes or errors."""
    store = _get_store()
    if isinstance(store, _SQLiteTTLStore):
        store.delete_analysis_status(type_name, run_id)


def get_running_analysis_run_id_for_ticker(type_name: str, ticker: str) -> Optional[int]:
    """Return run_id for a running analysis of this ticker, or None. Used to show progress in UI."""
    store = _get_store()
    if isinstance(store, _SQLiteTTLStore):
        return store.get_running_analysis_run_id_for_ticker(type_name, ticker)
    return None


def list_running_analyses(type_name: str) -> List[Dict[str, Any]]:
    """Return all running analyses for this type (e.g. 'ticker'). For admin UI."""
    store = _get_store()
    if isinstance(store, _SQLiteTTLStore):
        return store.list_running_analyses(type_name)
    return []


def set_stop_requested(run_id: int) -> None:
    """Record that this run_id was requested to stop (so the analysis thread can exit)."""
    store = _get_store()
    if isinstance(store, _SQLiteTTLStore):
        store.set_stop_requested(run_id)


def get_stop_requested(run_id: int) -> bool:
    """Return True if stop was requested for this run_id."""
    store = _get_store()
    if isinstance(store, _SQLiteTTLStore):
        return store.get_stop_requested(run_id)
    return False


def clear_stop_requested(run_id: int) -> None:
    """Clear the stop request for this run_id (e.g. after analysis has exited)."""
    store = _get_store()
    if isinstance(store, _SQLiteTTLStore):
        store.clear_stop_requested(run_id)
