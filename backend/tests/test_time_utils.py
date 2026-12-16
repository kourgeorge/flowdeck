from datetime import datetime, timedelta, timezone

from utils.time_utils import as_utc, utc_iso


def test_none_stays_none():
    assert as_utc(None) is None
    assert utc_iso(None) is None


def test_zoneless_time_is_marked_utc():
    value = datetime(2026, 12, 12, 9, 30)
    result = as_utc(value)
    assert result == datetime(2026, 12, 12, 9, 30, tzinfo=timezone.utc)
    assert result.tzinfo is timezone.utc
    assert utc_iso(value) == "2026-12-12T09:30:00+00:00"


def test_zoned_time_is_converted_not_relabelled():
    plus_two = timezone(timedelta(hours=2))
    value = datetime(2026, 12, 12, 9, 30, tzinfo=plus_two)
    result = as_utc(value)
    assert result.tzinfo is timezone.utc
    assert (result.hour, result.minute) == (7, 30)
    assert result == value
    assert utc_iso(value) == "2026-12-12T07:30:00+00:00"
