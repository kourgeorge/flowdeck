"""Admin responses always send times in UTC with an explicit +00:00.

SQLite returns zoneless datetimes that are really UTC, and a zoned value must be
converted rather than relabelled, or a +02:00 time would shift by two hours.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from routers.admin import TZAwareBaseModel


class _Row(TZAwareBaseModel):
    at: Optional[datetime] = None
    label: str = "x"


def test_naive_datetime_serializes_as_utc():
    row = _Row(at=datetime(2026, 3, 1, 9, 30))
    assert row.model_dump(mode="json")["at"] == "2026-03-01T09:30:00+00:00"


def test_zoned_datetime_is_converted_to_utc():
    athens = timezone(timedelta(hours=2))
    row = _Row(at=datetime(2026, 3, 1, 9, 30, tzinfo=athens))
    assert row.model_dump(mode="json")["at"] == "2026-03-01T07:30:00+00:00"


def test_non_datetime_fields_pass_through():
    dumped = _Row().model_dump(mode="json")
    assert dumped == {"at": None, "label": "x"}
