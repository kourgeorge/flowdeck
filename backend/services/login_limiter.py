"""Failed-login limiter for POST /api/auth/login.

Without it anyone could guess a password at full speed: a scout sent 200 wrong
passwords to one account (all 401) and the right one still worked, minimum
password length is 6, and nginx has no limit_req in front of the backend.

Failures are counted per lowercased email and per client IP in a sliding
window. The state lives in this process's memory; the backend runs as one
process, and a restart clears it (same trade-off as the contact form limit).
The check runs before the password is looked at, so a locked request costs no
bcrypt work and gives no hint whether the password was right.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Optional

WINDOW_SECONDS = 15 * 60
MAX_FAILURES_PER_EMAIL = 10
# Higher than the per-email cap so a shared office/NAT address doesn't lock
# out colleagues, but low enough to stop spraying one password across many
# accounts from a single address.
MAX_FAILURES_PER_IP = 30
# Bound on tracked keys per table, so a flood of made-up emails can't grow
# memory without limit.
_MAX_KEYS = 50_000

LOCKED_MESSAGE = "Too many failed login attempts. Please wait and try again."

# Indirection so tests can move the clock without sleeping.
_clock = time.monotonic

_by_email: dict[str, deque[float]] = {}
_by_ip: dict[str, deque[float]] = {}
_lock = threading.Lock()


def normalize_email(email: str) -> str:
    # Same normalisation auth_service.login uses to find the user, so
    # "Ada@X.com" and "ada@x.com " share one counter.
    return (email or "").strip().lower()


def reset() -> None:
    """Clear all limiter state (used by tests)."""
    with _lock:
        _by_email.clear()
        _by_ip.clear()


def _prune(q: deque[float], cutoff: float) -> None:
    while q and q[0] <= cutoff:
        q.popleft()


def _wait_seconds(table: dict[str, deque[float]], key: str, limit: int, now: float) -> float:
    q = table.get(key)
    if not q:
        return 0.0
    _prune(q, now - WINDOW_SECONDS)
    if not q:
        del table[key]
        return 0.0
    if len(q) < limit:
        return 0.0
    # The lock lifts when enough old failures leave the window to drop below
    # the limit; with exactly `limit` counted that is the oldest one.
    return q[len(q) - limit] + WINDOW_SECONDS - now


def retry_after(email: str, ip: str) -> Optional[int]:
    """Return seconds to wait if this email or IP is locked, else None."""
    now = _clock()
    with _lock:
        wait = max(
            _wait_seconds(_by_email, normalize_email(email), MAX_FAILURES_PER_EMAIL, now),
            _wait_seconds(_by_ip, ip, MAX_FAILURES_PER_IP, now),
        )
    if wait <= 0:
        return None
    return max(1, math.ceil(wait))


def _add(table: dict[str, deque[float]], key: str, now: float) -> None:
    if key not in table and len(table) >= _MAX_KEYS:
        cutoff = now - WINDOW_SECONDS
        for k in [k for k, q in table.items() if not q or q[-1] <= cutoff]:
            del table[k]
        while len(table) >= _MAX_KEYS:
            del table[next(iter(table))]
    table.setdefault(key, deque()).append(now)


def record_failure(email: str, ip: str) -> None:
    now = _clock()
    with _lock:
        _add(_by_email, normalize_email(email), now)
        _add(_by_ip, ip, now)


def record_success(email: str) -> None:
    """A correct password clears that email's count (not the IP's, so one
    known account can't be used to reset an IP that is spraying others)."""
    with _lock:
        _by_email.pop(normalize_email(email), None)
