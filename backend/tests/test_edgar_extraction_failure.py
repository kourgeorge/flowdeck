"""
A failed LLM section extraction must not be cached as an empty filing.

One LLM timeout on a 6-K (the usual LLM-fallback path) used to be stored for 24h as
six empty sections and reported with error None. These tests drive
get_filing_content with fetchers and the LLM monkeypatched out: no network.
"""
import pytest

from services import edgar_service as es
from services.edgar_service import EXTRACTION_FAILED_MESSAGE, EdgarService

# Narrative with no ITEM headings or section anchors, so the deterministic tiers find
# nothing and the LLM fallback runs.
FREE_FORM_HTML = "<html><body><p>" + ("Quarterly update from the company. " * 50) + "</p></body></html>"

FILING = {
    "form": "6-K",
    "filing_date": "2026-11-01",
    "accession_number": "0000000000-26-000001",
    "url": "https://example.invalid/primary.htm",
}


class _Result:
    risk_factors = ""
    management_discussion_and_analysis = ""
    competition = ""
    business_overview = ""
    legal_proceedings = ""
    market_risk_disclosures = ""


def _service(monkeypatch, invoke):
    """EdgarService with fetchers stubbed and an LLM chain whose invoke is `invoke`."""
    svc = EdgarService()
    calls = {"llm": 0}

    monkeypatch.setattr(
        svc, "get_filings", lambda ticker: {"filings": [dict(FILING)], "cik": "1", "error": None}
    )
    monkeypatch.setattr(svc, "_fetch_filing_documents", lambda *a, **k: [FREE_FORM_HTML])
    monkeypatch.setattr(svc, "_extract_sections_sec2md", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_extract_sections_anchors", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_get_extraction_llm", lambda: object())

    class _Chain:
        def invoke(self, prompt):
            calls["llm"] += 1
            return invoke()

    monkeypatch.setattr(es, "structured_output", lambda llm, schema: _Chain())
    return svc, calls


def _raise_timeout():
    raise TimeoutError("LLM timed out")


@pytest.mark.parametrize("invoke", [_raise_timeout, lambda: None], ids=["raises", "returns_none"])
def test_failed_llm_extraction_is_flagged_and_not_cached(monkeypatch, invoke):
    svc, calls = _service(monkeypatch, invoke)

    first = svc.get_filing_content("ACME", form="6-K")
    assert len(first["filings"]) == 1
    filing = first["filings"][0]
    assert filing["extraction_error"] == EXTRACTION_FAILED_MESSAGE
    assert not any(filing["sections"].values())
    assert svc._extraction_cache == {}

    svc.get_filing_content("ACME", form="6-K")
    assert calls["llm"] == 2


def test_successful_empty_llm_extraction_is_cached(monkeypatch):
    svc, calls = _service(monkeypatch, _Result)

    first = svc.get_filing_content("ACME", form="6-K")
    filing = first["filings"][0]
    assert "extraction_error" not in filing
    assert not any(filing["sections"].values())
    assert len(svc._extraction_cache) == 1

    second = svc.get_filing_content("ACME", form="6-K")
    assert "extraction_error" not in second["filings"][0]
    assert calls["llm"] == 1
