"""
SEC explorer tools must not turn an unfetchable filing or a bad search pattern
into "the filing says nothing".

The backend answers {"filings": [], "error": None} when SEC.gov fails or the
ticker has no filing of that form. That used to become an empty explorer, cached
for the rest of the worker's life, whose tools reported "No competitor signals"
or "No TOC found" (or raised AttributeError). Invalid regexes such as
"Microsoft (Azure" were reported as "No matches".

`_get` is faked; no network.
"""
import pytest

from ai_engine.tradingagents.datasources import info_service_client as isc
from ai_engine.tradingagents.agents.utils import sec_explorer_tools as tools

UNLOADED = "could not be loaded"

EMPTY_RESPONSE = {"filings": [], "error": None}

FILING_TEXT = "\n".join([
    "Item 1. Business",
    "We compete with Microsoft (Azure).",
    "Our competitors include several large cloud providers.",
    "Item 1A. Risk Factors",
    "Intense competition may cause pricing pressure.",
])

REAL_RESPONSE = {
    "filings": [{
        "form": "10-K",
        "filing_date": "2026-02-01",
        "accession_number": "0000000000-26-000001",
        "text": FILING_TEXT,
        "char_count": len(FILING_TEXT),
    }],
    "error": None,
}


@pytest.fixture
def fake_backend(monkeypatch):
    state = {"response": EMPTY_RESPONSE, "calls": 0}

    def fake_get(session, base_url, path, params=None, timeout=60):
        state["calls"] += 1
        return state["response"]

    monkeypatch.setattr(isc, "_get", fake_get)
    monkeypatch.setattr(isc, "_get_info_service_base_url", lambda: "http://info.test")
    # Start and end every test with an empty filing cache, so a good ACME
    # filing cached by one test cannot answer another test's "first load fails".
    tools._clear_explorer_cache()
    yield state
    tools._clear_explorer_cache()


def _all_tool_calls():
    t = "ACME"
    return {
        "grep_sec_filing": lambda: tools.grep_sec_filing.invoke(
            {"ticker": t, "form": "10-K", "pattern": "compet"}),
        "read_sec_section": lambda: tools.read_sec_section.invoke(
            {"ticker": t, "form": "10-K", "section": "business"}),
        "get_sec_toc": lambda: tools.get_sec_toc.invoke({"ticker": t, "form": "10-K"}),
        "get_sec_stats": lambda: tools.get_sec_stats.invoke({"ticker": t, "form": "10-K"}),
        "read_sec_lines": lambda: tools.read_sec_lines.invoke(
            {"ticker": t, "form": "10-K", "start": 1, "end": 5}),
        "extract_competitors": lambda: tools.extract_competitors.invoke(
            {"ticker": t, "form": "10-K"}),
        "extract_tam_disclosures": lambda: tools.extract_tam_disclosures.invoke(
            {"ticker": t, "form": "10-K"}),
        "extract_customer_concentration": lambda: tools.extract_customer_concentration.invoke(
            {"ticker": t, "form": "10-K"}),
        "extract_porter_signals": lambda: tools.extract_porter_signals.invoke(
            {"ticker": t, "form": "10-K"}),
    }


def test_empty_filings_response_sets_error(fake_backend):
    result = isc.get_edgar_full_text("ACME", form="10-K")
    assert result["error"]
    assert "10-K" in result["error"]
    assert result["text"] == ""


def test_every_tool_covered():
    # Guard: a new @tool in the module must be added to _all_tool_calls.
    from langchain_core.tools import BaseTool

    names = {n for n, v in vars(tools).items() if isinstance(v, BaseTool)}
    assert names == set(_all_tool_calls())


def test_every_tool_refuses_when_filing_unavailable(fake_backend):
    for name, call in _all_tool_calls().items():
        out = call()
        assert UNLOADED in out, f"{name} returned {out!r}"
        assert "do not draw conclusions" in out
    assert not tools._explorers


def test_empty_text_with_filing_metadata_also_refused(fake_backend):
    fake_backend["response"] = {
        "filings": [{"form": "10-K", "filing_date": "2026-02-01", "text": "   "}],
        "error": None,
    }
    out = tools.extract_competitors.invoke({"ticker": "ACME", "form": "10-K"})
    assert UNLOADED in out


def test_failure_is_not_cached(fake_backend):
    out = tools.get_sec_toc.invoke({"ticker": "ACME", "form": "10-K"})
    assert UNLOADED in out

    fake_backend["response"] = REAL_RESPONSE
    out = tools.get_sec_toc.invoke({"ticker": "ACME", "form": "10-K"})
    assert UNLOADED not in out
    assert "Item 1: Business" in out

    # The good filing is cached: no further fetch.
    calls = fake_backend["calls"]
    tools.get_sec_stats.invoke({"ticker": "ACME", "form": "10-K"})
    assert fake_backend["calls"] == calls


def test_invalid_regex_falls_back_to_literal_search(fake_backend):
    fake_backend["response"] = REAL_RESPONSE
    out = tools.grep_sec_filing.invoke(
        {"ticker": "ACME", "form": "10-K", "pattern": "Microsoft (Azure"})
    assert "1 matches" in out
    assert "We compete with Microsoft (Azure)." in out


def test_invalid_regex_with_no_literal_match_says_so(fake_backend):
    fake_backend["response"] = REAL_RESPONSE
    out = tools.grep_sec_filing.invoke(
        {"ticker": "ACME", "form": "10-K", "pattern": "*competition"})
    assert out.startswith("No matches for literal text '*competition'")
    assert "not a valid regex" in out
