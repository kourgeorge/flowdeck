"""Tests for the shared sliding window and slot limit used by the rate limits."""

import threading
from types import SimpleNamespace

from services.rate_window import SlidingWindow, SlotLimit, client_ip


def _window(window=10, max_keys=100):
    now = [1000.0]
    return SlidingWindow(window, max_keys, clock=lambda: now[0]), now


def test_hits_expire_after_window():
    w, now = _window(window=10)
    w.add("a")
    now[0] += 5
    w.add("a")
    assert w.count("a") == 2
    now[0] += 5  # first hit is now exactly `window` old: it no longer counts
    assert w.count("a") == 1
    now[0] += 5
    assert w.count("a") == 0
    assert "a" not in w  # an emptied key is dropped, not kept around


def test_wait_seconds_until_below_limit():
    w, now = _window(window=10)
    assert w.wait_seconds("a", 2) == 0.0
    w.add("a")
    now[0] += 3
    w.add("a")
    # At the limit: wait until the oldest hit leaves the window.
    assert w.wait_seconds("a", 2) == 7
    assert w.wait_seconds("a", 3) == 0.0  # under a higher limit
    now[0] += 1
    w.add("a")
    # Three hits, limit two: free once the two oldest have left.
    assert w.wait_seconds("a", 2) == 9
    now[0] += 9
    assert w.wait_seconds("a", 2) == 0.0


def test_discard_and_clear():
    w, _ = _window()
    w.add("a")
    w.add("b")
    w.discard("a")
    w.discard("missing")
    assert w.count("a") == 0 and w.count("b") == 1
    w.clear()
    assert len(w) == 0


def test_full_table_drops_expired_keys_first():
    w, now = _window(window=10, max_keys=3)
    w.add("old1")
    w.add("old2")
    now[0] += 5
    w.add("live")
    now[0] += 6  # old1 and old2 expired, live still counts
    w.add("new")
    assert "old1" not in w and "old2" not in w
    assert w.count("live") == 1 and w.count("new") == 1


def test_full_table_then_drops_oldest_inserted():
    w, now = _window(window=10, max_keys=3)
    for k in ("first", "second", "third"):
        w.add(k)
        now[0] += 1
    w.add("fourth")
    assert "first" not in w
    assert all(k in w for k in ("second", "third", "fourth"))
    # Adding to a key already tracked never evicts anything.
    w.add("second")
    assert len(w) == 3 and w.count("second") == 2


def test_client_ip_uses_socket_peer_only():
    req = SimpleNamespace(client=SimpleNamespace(host="203.0.113.5"), headers={"X-Forwarded-For": "1.2.3.4"})
    assert client_ip(req) == "203.0.113.5"
    assert client_ip(SimpleNamespace(client=None)) == "unknown"


def test_slot_limit_take_wait_give_back_clear():
    now = [1000.0]
    slots = SlotLimit(2, 10, 100, clock=lambda: now[0])
    assert slots.try_take("a") is None
    now[0] += 3.2
    assert slots.try_take("a") is None
    # Full: the oldest slot frees at 1010, 6.8s away, rounded up to whole seconds.
    assert slots.try_take("a") == 7
    assert slots.try_take("b") is None  # keys are counted apart
    # A tiny wait still answers at least 1 second.
    now[0] = 1009.99
    assert slots.try_take("a") == 1
    slots.give_back("a")  # hands back the newest slot, so one is free again
    assert slots.try_take("a") is None
    assert slots.try_take("a") is not None
    slots.clear()
    assert slots.try_take("a") is None
    assert slots.try_take("b") is None


def test_slot_limit_parallel_takes_never_exceed_limit():
    slots = SlotLimit(5, 60, 100, clock=lambda: 1000.0)
    start = threading.Barrier(40)
    taken = []

    def worker():
        start.wait()
        if slots.try_take("ip") is None:
            taken.append(1)

    threads = [threading.Thread(target=worker) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(taken) == 5
