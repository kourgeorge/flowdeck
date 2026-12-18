"""days_ago on a report dict: a report made today must say 0, not 1.

The API docs tell agents to pay for a fresh run when a report looks stale,
so a 5-minute-old report that reads as a day old costs them tokens for nothing.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from services.report_service import _report_row_to_dict


def _row(meta):
    return SimpleNamespace(metadata_json=json.dumps(meta), content="")


def _iso(dt):
    return dt.isoformat()


def test_fresh_report_with_yesterdays_analysis_date_is_zero_days_old():
    # analysis_date can be yesterday for users in time zones behind UTC.
    now = datetime.now(timezone.utc)
    meta = {
        "analysis_date": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
        "generated_at": _iso(now - timedelta(minutes=5)),
    }
    assert _report_row_to_dict(_row(meta), meta["analysis_date"])["days_ago"] == 0


def test_generated_at_three_days_ago_is_three():
    now = datetime.now(timezone.utc)
    meta = {
        "analysis_date": (now - timedelta(days=3)).strftime("%Y-%m-%d"),
        "generated_at": _iso(now - timedelta(days=3, minutes=1)),
    }
    assert _report_row_to_dict(_row(meta), meta["analysis_date"])["days_ago"] == 3


def test_no_generated_at_counts_from_analysis_date():
    date = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    assert _report_row_to_dict(_row({"analysis_date": date}), date)["days_ago"] == 2


def test_unparseable_generated_at_falls_back_to_analysis_date():
    date = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    meta = {"analysis_date": date, "generated_at": "not a timestamp"}
    assert _report_row_to_dict(_row(meta), date)["days_ago"] == 2


def test_neither_field_is_none():
    assert _report_row_to_dict(_row({}), "")["days_ago"] is None
