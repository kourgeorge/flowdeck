"""Shared pieces of the in-memory rate limits (login lock, sign-up, contact
form and "Email this brief").

Both limits used to carry their own copy of the same sliding-window code,
including the key-cap clean-up, and neither copy had a test of its own.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Callable, Optional

from fastapi import Request


def client_ip(request: Request) -> str:
    """Client address for rate limits (contact form and login)."""
    # We use the socket peer address and deliberately ignore X-Forwarded-For:
    # nothing in the app trusts that header, and port 8002 is also published
    # directly in docker/compose.yml, so a caller could set it to any value and
    # dodge the limit. uvicorn only rewrites client.host from proxy headers
    # when the peer is in --forwarded-allow-ips.
    return request.client.host if request.client else "unknown"


class SlidingWindow:
    """Timestamps per key, counted over the last `window` seconds.

    Not thread-safe on its own: callers hold their own lock, because they need
    a check and an add (or two windows) to happen as one step.
    """

    def __init__(
        self,
        window: float,
        max_keys: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window = window
        # Bound on tracked keys, so a flood of made-up emails or rotating
        # addresses can't grow memory without limit.
        self.max_keys = max_keys
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}

    def __len__(self) -> int:
        return len(self._hits)

    def __contains__(self, key: str) -> bool:
        return key in self._hits

    def _live(self, key: str, now: float) -> deque[float] | None:
        """The key's hits still inside the window; drops the key if none are."""
        q = self._hits.get(key)
        if not q:
            return None
        cutoff = now - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            del self._hits[key]
            return None
        return q

    def count(self, key: str) -> int:
        q = self._live(key, self.clock())
        return len(q) if q else 0

    def wait_seconds(self, key: str, limit: int) -> float:
        """Seconds until `key` drops below `limit` hits (0 if it already is)."""
        now = self.clock()
        q = self._live(key, now)
        if not q or len(q) < limit:
            return 0.0
        # The key is under the limit again once enough old hits leave the
        # window; with exactly `limit` counted that is the oldest one.
        return q[len(q) - limit] + self.window - now

    def add(self, key: str) -> None:
        now = self.clock()
        if key not in self._hits and len(self._hits) >= self.max_keys:
            # Drop keys whose hits have all expired; if still full, drop the
            # oldest-inserted keys rather than refuse everyone.
            cutoff = now - self.window
            for k in [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]:
                del self._hits[k]
            while len(self._hits) >= self.max_keys:
                del self._hits[next(iter(self._hits))]
        self._hits.setdefault(key, deque()).append(now)

    def remove_latest(self, key: str) -> None:
        """Take back the newest hit for `key` (a try counted up front that
        turned out not to be a failure)."""
        q = self._hits.get(key)
        if q:
            q.pop()
        if key in self._hits and not q:
            del self._hits[key]

    def discard(self, key: str) -> None:
        self._hits.pop(key, None)

    def clear(self) -> None:
        self._hits.clear()


class SlotLimit:
    """At most `limit` slots per key in the last `window` seconds, thread-safe.

    Sign-up, contact and "Email this brief" each had their own copy of this
    (a window, a lock, check-then-add in one locked step, and a hand-back for
    tries that should not count).
    """

    def __init__(
        self,
        limit: int,
        window: float,
        max_keys: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self._hits = SlidingWindow(window, max_keys, clock=clock)
        self._lock = threading.Lock()

    def try_take(self, key: str) -> Optional[int]:
        """Take a slot for `key` (None), or return whole seconds to wait (>= 1).

        The check and the take happen under one lock, so a burst of parallel
        requests can't all see a free slot before any is counted.
        """
        with self._lock:
            if self._hits.count(key) >= self.limit:
                wait = self._hits.wait_seconds(key, self.limit)
                return max(1, math.ceil(wait))
            self._hits.add(key)
            return None

    def give_back(self, key: str) -> None:
        """Hand back the newest slot for `key` (the try should not count)."""
        with self._lock:
            self._hits.remove_latest(key)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()
