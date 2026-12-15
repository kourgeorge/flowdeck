"""ETF detection must trust Yahoo's type fields over name keywords.

Northern Trust, Vornado Realty Trust and most REITs/banks named "... Trust"
used to be treated as ETFs because the name check ran even when Yahoo said
QuoteType "EQUITY". That cost them their SEC and fundamentals reports and
gave them an index-fund valuation instead of DCF / multiples.
"""

import json

import pytest

from ai_engine.tradingagents.agents.utils import fundamental_data_tools
from ai_engine.tradingagents.agents.utils.valuation.peers import _is_index_or_etf


CASES = [
    # (fundamentals, expected_is_etf)
    ({"Name": "Northern Trust Corporation", "QuoteType": "EQUITY"}, False),
    ({"Name": "Vornado Realty Trust", "QuoteType": "EQUITY"}, False),
    ({"Name": "Federal Realty Investment Trust", "QuoteType": "EQUITY"}, False),
    ({"Name": "Apple Inc.", "QuoteType": "EQUITY"}, False),
    ({"Name": "Vornado Realty Trust", "AssetType": "Common Stock"}, False),
    ({"Name": "SPDR S&P 500 ETF Trust", "QuoteType": "ETF"}, True),
    ({"Name": "Fidelity Contrafund", "QuoteType": "MUTUALFUND"}, True),
    ({"Name": "S&P 500", "QuoteType": "INDEX"}, True),
    # No type info: keep the old name-keyword fallback.
    ({"Name": "Some Realty Trust"}, True),
    ({"Name": "Apple Inc."}, False),
]


def _ids():
    return [f"{c[0].get('Name')}|{c[0].get('QuoteType') or c[0].get('AssetType') or 'none'}" for c in CASES]


@pytest.mark.parametrize("fundamentals,expected", CASES, ids=_ids())
def test_valuation_helper(fundamentals, expected):
    assert _is_index_or_etf(fundamentals) is expected


@pytest.mark.parametrize("fundamentals,expected", CASES, ids=_ids())
def test_analyst_gate_matches_valuation_helper(monkeypatch, fundamentals, expected):
    monkeypatch.setattr(
        fundamental_data_tools,
        "get_fundamentals_via_service",
        lambda ticker: json.dumps(fundamentals),
    )
    result = fundamental_data_tools.is_etf_or_index("XYZ")
    assert result is expected
    assert result is _is_index_or_etf(fundamentals)


def test_type_in_nested_profile_is_respected(monkeypatch):
    fundamentals = {"profile": {"longName": "Northern Trust Corporation", "quoteType": "EQUITY"}}
    monkeypatch.setattr(
        fundamental_data_tools, "get_fundamentals_via_service", lambda ticker: fundamentals
    )
    assert _is_index_or_etf(fundamentals) is False
    assert fundamental_data_tools.is_etf_or_index("NTRS") is False
