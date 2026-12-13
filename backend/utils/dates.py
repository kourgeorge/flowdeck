"""Shared strict YYYY-MM-DD check for user-supplied dates (routes and services)."""

from datetime import datetime


def is_strict_iso_date(value: object) -> bool:
    """True only for a real date spelled exactly YYYY-MM-DD.

    strptime alone is lenient: it accepts "2026-1-5", "2026-01- 5" and full-width
    digits, which then reached vendors (T-308, T-365) or were stored under a slot
    that history lookups never match. Formatting the parsed date back and requiring
    it to equal the input refuses every other spelling.
    """
    if not isinstance(value, str):
        return False
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") == value
    except ValueError:
        return False
