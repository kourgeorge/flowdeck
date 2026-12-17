from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import data_cache


class TestDataCacheSingleFlight(unittest.TestCase):
    def setUp(self) -> None:
        self._original_store = data_cache._store
        data_cache._store = data_cache._TTLStore(maxsize=128)
        data_cache.clear_cache()

    def tearDown(self) -> None:
        data_cache.clear_cache()
        data_cache._store = self._original_store

    def test_get_cached_singleflight_dedupes_concurrent_fetches(self) -> None:
        started = threading.Event()
        release = threading.Event()
        fetch_calls = 0
        fetch_lock = threading.Lock()
        results: list[dict] = []
        errors: list[BaseException] = []

        def fetch() -> dict:
            nonlocal fetch_calls
            with fetch_lock:
                fetch_calls += 1
            started.set()
            self.assertTrue(release.wait(2.0), "Timed out waiting to release leader fetch")
            return {"value": 42}

        def worker() -> None:
            try:
                results.append(data_cache.get_cached("sf:key", 60, fetch))
            except BaseException as exc:  # pragma: no cover - asserted via errors collection
                errors.append(exc)

        leader = threading.Thread(target=worker)
        follower = threading.Thread(target=worker)

        leader.start()
        self.assertTrue(started.wait(2.0), "Leader fetch did not start in time")
        follower.start()
        time.sleep(0.05)
        release.set()

        leader.join(2.0)
        follower.join(2.0)

        self.assertFalse(errors)
        self.assertEqual(fetch_calls, 1)
        self.assertEqual(results, [{"value": 42}, {"value": 42}])

    def test_get_cached_batch_singleflight_dedupes_concurrent_fetches(self) -> None:
        started = threading.Event()
        release = threading.Event()
        batch_calls = 0
        batch_lock = threading.Lock()
        results: list[dict] = []
        errors: list[BaseException] = []

        def batch_fetch(keys: list[str]) -> dict:
            nonlocal batch_calls
            with batch_lock:
                batch_calls += 1
            self.assertEqual(keys, ["sf:batch"])
            started.set()
            self.assertTrue(release.wait(2.0), "Timed out waiting to release leader batch fetch")
            return {"sf:batch": {"value": 99}}

        def worker() -> None:
            try:
                results.append(data_cache.get_cached_batch([("sf:batch", 60)], batch_fetch))
            except BaseException as exc:  # pragma: no cover - asserted via errors collection
                errors.append(exc)

        leader = threading.Thread(target=worker)
        follower = threading.Thread(target=worker)

        leader.start()
        self.assertTrue(started.wait(2.0), "Leader batch fetch did not start in time")
        follower.start()
        time.sleep(0.05)
        release.set()

        leader.join(2.0)
        follower.join(2.0)

        self.assertFalse(errors)
        self.assertEqual(batch_calls, 1)
        self.assertEqual(results, [{"sf:batch": {"value": 99}}, {"sf:batch": {"value": 99}}])

    def test_get_cached_clears_inflight_after_failure(self) -> None:
        started = threading.Event()
        release = threading.Event()
        fetch_calls = 0
        fetch_lock = threading.Lock()
        errors: list[BaseException] = []

        def failing_fetch() -> dict:
            nonlocal fetch_calls
            with fetch_lock:
                fetch_calls += 1
            started.set()
            self.assertTrue(release.wait(2.0), "Timed out waiting to release failing leader fetch")
            raise RuntimeError("boom")

        def worker() -> None:
            try:
                data_cache.get_cached("sf:error", 60, failing_fetch)
            except BaseException as exc:
                errors.append(exc)

        leader = threading.Thread(target=worker)
        follower = threading.Thread(target=worker)

        leader.start()
        self.assertTrue(started.wait(2.0), "Failing leader fetch did not start in time")
        follower.start()
        time.sleep(0.05)
        release.set()

        leader.join(2.0)
        follower.join(2.0)

        self.assertEqual(fetch_calls, 1)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(isinstance(exc, RuntimeError) for exc in errors))

        retry_calls = 0

        def succeeding_fetch() -> dict:
            nonlocal retry_calls
            retry_calls += 1
            return {"value": "ok"}

        retry_result = data_cache.get_cached("sf:error", 60, succeeding_fetch)
        self.assertEqual(retry_calls, 1)
        self.assertEqual(retry_result, {"value": "ok"})

    def test_get_cached_with_origin_recovers_when_leader_is_wedged(self) -> None:
        started = threading.Event()
        leader_release = threading.Event()

        def wedged_fetch() -> dict:
            started.set()
            leader_release.wait(5.0)
            return {"value": "leader-too-slow"}

        leader = threading.Thread(
            target=data_cache.get_cached, args=("sf:wedged", 60, wedged_fetch), daemon=True
        )
        leader.start()
        self.assertTrue(started.wait(2.0), "Leader fetch did not start in time")

        original_timeout = data_cache._FOLLOWER_WAIT_TIMEOUT_SEC
        data_cache._FOLLOWER_WAIT_TIMEOUT_SEC = 0.2
        self.addCleanup(setattr, data_cache, "_FOLLOWER_WAIT_TIMEOUT_SEC", original_timeout)

        fallback_calls = 0

        def fallback_fetch() -> dict:
            nonlocal fallback_calls
            fallback_calls += 1
            return {"value": "fallback"}

        value, from_cache = data_cache.get_cached_with_origin("sf:wedged", 60, fallback_fetch)

        self.assertEqual(value, {"value": "fallback"})
        self.assertFalse(from_cache)
        self.assertEqual(fallback_calls, 1)
        self.assertNotIn("sf:wedged", data_cache._inflight_calls)

        leader_release.set()
        leader.join(2.0)

    def test_get_cached_batch_omits_wedged_key(self) -> None:
        started = threading.Event()
        leader_release = threading.Event()

        def wedged_batch_fetch(keys: list[str]) -> dict:
            started.set()
            leader_release.wait(5.0)
            return {k: {"value": "leader-too-slow"} for k in keys}

        leader = threading.Thread(
            target=data_cache.get_cached_batch,
            args=([("sf:batch-wedged", 60)], wedged_batch_fetch),
            daemon=True,
        )
        leader.start()
        self.assertTrue(started.wait(2.0), "Leader batch fetch did not start in time")

        original_timeout = data_cache._FOLLOWER_WAIT_TIMEOUT_SEC
        data_cache._FOLLOWER_WAIT_TIMEOUT_SEC = 0.2
        self.addCleanup(setattr, data_cache, "_FOLLOWER_WAIT_TIMEOUT_SEC", original_timeout)

        def batch_fetch(keys: list[str]) -> dict:
            return {k: {"value": "ok"} for k in keys if k != "sf:batch-wedged"}

        result = data_cache.get_cached_batch(
            [("sf:batch-wedged", 60), ("sf:batch-ok", 60)], batch_fetch
        )

        self.assertNotIn("sf:batch-wedged", result)
        self.assertEqual(result.get("sf:batch-ok"), {"value": "ok"})
        self.assertNotIn("sf:batch-wedged", data_cache._inflight_calls)

        leader_release.set()
        leader.join(2.0)

    def _install_flaky_store(self, fail_on_get_calls: set[int]) -> data_cache._TTLStore:
        """Swap in a store whose Nth get() raises, like SQLite's "database is locked"."""
        import sqlite3

        store = data_cache._TTLStore(maxsize=128)
        real_get = store.get
        calls = 0

        def flaky_get(key):
            nonlocal calls
            calls += 1
            if calls in fail_on_get_calls:
                raise sqlite3.OperationalError("database is locked")
            return real_get(key)

        store.get = flaky_get  # type: ignore[method-assign]
        data_cache._store = store
        return store

    def test_get_cached_batch_reread_failure_frees_inflight_keys(self) -> None:
        import sqlite3

        # Two keys miss on the first pass (gets 1-2); the leader re-read of the
        # first key (get 3) succeeds, the second (get 4) raises.
        self._install_flaky_store({4})

        def batch_fetch(keys: list[str]) -> dict:
            raise AssertionError("batch fetch should not run when the re-read raises")

        with self.assertRaises(sqlite3.OperationalError):
            data_cache.get_cached_batch([("sf:reread-a", 60), ("sf:reread-b", 60)], batch_fetch)

        self.assertNotIn("sf:reread-a", data_cache._inflight_calls)
        self.assertNotIn("sf:reread-b", data_cache._inflight_calls)

        # Keep the real 35 s follower timeout: a leaked key would stall here.
        fetched: list[list[str]] = []

        def good_fetch(keys: list[str]) -> dict:
            fetched.append(list(keys))
            return {k: {"value": k} for k in keys}

        started = time.monotonic()
        result = data_cache.get_cached_batch([("sf:reread-a", 60), ("sf:reread-b", 60)], good_fetch)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(fetched, [["sf:reread-a", "sf:reread-b"]])
        self.assertEqual(
            result, {"sf:reread-a": {"value": "sf:reread-a"}, "sf:reread-b": {"value": "sf:reread-b"}}
        )

    def test_get_cached_batch_single_key_reread_failure_frees_inflight_key(self) -> None:
        import sqlite3

        self._install_flaky_store({2})

        with self.assertRaises(sqlite3.OperationalError):
            data_cache.get_cached_batch([("sf:reread-one", 60)], lambda keys: {})

        self.assertNotIn("sf:reread-one", data_cache._inflight_calls)

        started = time.monotonic()
        result = data_cache.get_cached_batch(
            [("sf:reread-one", 60)], lambda keys: {k: {"value": "ok"} for k in keys}
        )
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(result, {"sf:reread-one": {"value": "ok"}})

    def test_get_cached_batch_fetch_failure_frees_all_keys(self) -> None:
        def failing_fetch(keys: list[str]) -> dict:
            raise RuntimeError("upstream down")

        with self.assertRaises(RuntimeError):
            data_cache.get_cached_batch([("sf:fail-a", 60), ("sf:fail-b", 60)], failing_fetch)

        self.assertNotIn("sf:fail-a", data_cache._inflight_calls)
        self.assertNotIn("sf:fail-b", data_cache._inflight_calls)

        started = time.monotonic()
        result = data_cache.get_cached_batch(
            [("sf:fail-a", 60), ("sf:fail-b", 60)], lambda keys: {k: {"value": k} for k in keys}
        )
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(set(result), {"sf:fail-a", "sf:fail-b"})

    def test_get_cached_batch_store_write_failure_frees_remaining_keys(self) -> None:
        store = data_cache._TTLStore(maxsize=128)
        real_set = store.set
        set_calls = 0

        def flaky_set(key, value, ttl):
            nonlocal set_calls
            set_calls += 1
            if set_calls == 2:
                raise OSError("disk full")
            return real_set(key, value, ttl)

        store.set = flaky_set  # type: ignore[method-assign]
        data_cache._store = store

        with self.assertRaises(OSError):
            data_cache.get_cached_batch(
                [("sf:set-a", 60), ("sf:set-b", 60), ("sf:set-c", 60)],
                lambda keys: {k: {"value": k} for k in keys},
            )

        for key in ("sf:set-a", "sf:set-b", "sf:set-c"):
            self.assertNotIn(key, data_cache._inflight_calls)

    def test_get_cached_batch_normal_mix_of_hits_and_misses(self) -> None:
        data_cache._get_store().set("sf:hit", {"value": "cached"}, 60)
        fetched: list[list[str]] = []

        def batch_fetch(keys: list[str]) -> dict:
            fetched.append(list(keys))
            return {"sf:miss": {"value": "fresh"}}

        result = data_cache.get_cached_batch(
            [("sf:hit", 60), ("sf:miss", 60), ("sf:absent", 60)], batch_fetch
        )

        self.assertEqual(fetched, [["sf:miss", "sf:absent"]])
        self.assertEqual(result, {"sf:hit": {"value": "cached"}, "sf:miss": {"value": "fresh"}})
        self.assertEqual(data_cache._get_store().get("sf:miss"), {"value": "fresh"})
        self.assertEqual(data_cache._inflight_calls, {})


if __name__ == "__main__":
    unittest.main()
