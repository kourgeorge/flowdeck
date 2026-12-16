"""Read times that came back from SQLite as UTC.

SQLite has no time-zone type, so SQLAlchemy hands back zoneless datetimes even
though every column is written in UTC. Treating them as local time shifted
schedules on non-UTC hosts (the scheduler double-charge bug) and sent clients
times without a zone. A time that already carries a zone is converted, not
relabelled: replace(tzinfo=utc) on a +02:00 value would move it two hours.
"""

from datetime import datetime, timezone
from typing import Optional


def as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Return value as an aware UTC datetime; None stays None."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def utc_iso(value: Optional[datetime]) -> Optional[str]:
    """ISO text of value in UTC with an explicit +00:00; None stays None."""
    utc = as_utc(value)
    return None if utc is None else utc.isoformat()
