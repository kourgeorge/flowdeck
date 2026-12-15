"""Shared checks for user-supplied dates (routes, services and the standalone runner)."""

from datetime import date, datetime, timezone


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


ANALYSIS_DATE_NOT_TODAY = "analysis_date must be today; past or future dates are not supported"


def today_utc_iso() -> str:
    """Today's date in UTC as YYYY-MM-DD, the default analysis date everywhere."""
    return datetime.now(timezone.utc).date().isoformat()


def is_analysis_date_today(value: str) -> bool:
    """True when a strict YYYY-MM-DD value is within one day of today's UTC date.

    The fundamentals and valuation tools ignore curr_date and read today's live
    data, and the "prior report" is picked by created_at, so a past date gives a
    report labelled e.g. February but built on today's prices (and it then becomes
    the ticker's latest). The HTTP routes and the standalone runner both refuse
    such dates through this one check. One day either side of the UTC date covers
    callers in other time zones. Call is_strict_iso_date first.
    """
    today = datetime.now(timezone.utc).date()
    return abs((date.fromisoformat(value) - today).days) <= 1
