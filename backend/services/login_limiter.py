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
from typing import Optional

from services.rate_window import SlidingWindow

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

# Indirection so tests can move the clock without sleeping; the windows look
# it up on every call, so monkeypatching `_clock` reaches both.
_clock = time.monotonic

_by_email = SlidingWindow(WINDOW_SECONDS, _MAX_KEYS, clock=lambda: _clock())
_by_ip = SlidingWindow(WINDOW_SECONDS, _MAX_KEYS, clock=lambda: _clock())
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


def retry_after(email: str, ip: str) -> Optional[int]:
    """Return seconds to wait if this email or IP is locked, else None."""
    with _lock:
        wait = max(
            _by_email.wait_seconds(normalize_email(email), MAX_FAILURES_PER_EMAIL),
            _by_ip.wait_seconds(ip, MAX_FAILURES_PER_IP),
        )
    if wait <= 0:
        return None
    return max(1, math.ceil(wait))


def record_failure(email: str, ip: str) -> None:
    with _lock:
        _by_email.add(normalize_email(email))
        _by_ip.add(ip)


def record_success(email: str) -> None:
    """A correct password clears that email's count (not the IP's, so one
    known account can't be used to reset an IP that is spraying others)."""
    with _lock:
        _by_email.discard(normalize_email(email))
