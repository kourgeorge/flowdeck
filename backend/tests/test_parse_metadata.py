"""parse_metadata is the one shared reader for stored metadata_json columns.

Seven services used to copy their own try/json.loads block, and several kept
a non-dict result (e.g. "[1]") that later crashed on `.get`. These cases pin
the shared contract: anything that is not a JSON object becomes {}.
"""
from types import SimpleNamespace

import pytest

from services.cost_facts import parse_metadata
from services.schedule_service import decode_metadata


@pytest.mark.parametrize("raw", [None, "", "not json", "{bad", "[1]", "null", "42", '"text"'])
def test_parse_metadata_returns_empty_dict_for_non_objects(raw):
    assert parse_metadata(raw) == {}


def test_parse_metadata_returns_good_dict():
    assert parse_metadata('{"digest_date": "2026-12-15", "priority_tickers": ["AAPL"]}') == {
        "digest_date": "2026-12-15",
        "priority_tickers": ["AAPL"],
    }


def test_schedule_decode_metadata_uses_shared_rules():
    assert decode_metadata(SimpleNamespace(metadata_json="[1]")) == {}
    assert decode_metadata(SimpleNamespace(metadata_json=None)) == {}
    assert decode_metadata(SimpleNamespace(metadata_json='{"user_note": "hi"}')) == {"user_note": "hi"}
