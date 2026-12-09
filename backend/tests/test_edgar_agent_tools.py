"""EDGAR agent tools: failed extractions are reported, and the deep-research tool sends `limit`.

T-202 made the backend mark a filing whose LLM section extraction failed with
`extraction_error` (empty sections). The SEC analyst tool used to render that as
"(none extracted)", which reads like "this filing has no risk factors". Separately the
deep-research tool sent `max_filings`, which /edgar-filing-content ignores, so it always
got one filing.
"""

import asyncio

import aiohttp

from ai_engine.stock_deep_research import tools as dr_tools
from ai_engine.tradingagents.agents.utils.resource_extraction import _is_error_output
from ai_engine.tradingagents.datasources import info_service_client as isc

FAILED = "Section extraction failed; try again later"


def _ok_filing(form="10-K", date="2026-02-01"):
    return {
        "form": form,
        "filing_date": date,
        "accession_number": "0000000000-26-000001",
        "sections": {"risk_factors": "Supply chain risk.", "management_mda": "Revenue grew.", "competition": ""},
    }


def _failed_filing(form="6-K", date="2026-03-01"):
    return {
        "form": form,
        "filing_date": date,
        "accession_number": "0000000000-26-000002",
        "sections": {},
        "extraction_error": FAILED,
    }


def _run_client(monkeypatch, payload):
    monkeypatch.setattr(isc, "_get", lambda *a, **k: payload)
    return isc.get_edgar_filing_content("abc", base_url="http://info.test")


def test_one_failed_filing_gets_failure_line_not_placeholders(monkeypatch):
    out = _run_client(monkeypatch, {"filings": [_ok_filing(), _failed_filing()], "error": None})
    ok_part, failed_part = out.split("## 6-K filed 2026-03-01", 1)
    assert "Section extraction failed for this filing (temporary)" in failed_part
    assert "do NOT conclude" in failed_part
    assert "(none extracted)" not in failed_part
    assert "Risk Factors" not in failed_part
    # The good filing is still rendered as before.
    assert "Supply chain risk." in ok_part
    assert not _is_error_output(out)


def test_all_filings_failed_is_an_error(monkeypatch):
    out = _run_client(monkeypatch, {"filings": [_failed_filing(), _failed_filing("10-K")], "error": None})
    assert out.startswith("Unable to load SEC filing content for ABC")
    assert "(none extracted)" not in out
    assert _is_error_output(out) is True


def test_normal_filing_output_unchanged(monkeypatch):
    out = _run_client(monkeypatch, {"filings": [_ok_filing()], "error": None})
    assert out == "\n".join(
        [
            "## 10-K filed 2026-02-01",
            "\n### Risk Factors\nSupply chain risk.",
            "\n### Management Discussion and Analysis\nRevenue grew.",
            "\n### Competition\n(none extracted)",
        ]
    )


class _FakeResp:
    status = 200

    async def text(self):
        return "ok"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _capture_params(monkeypatch, max_filings):
    seen = {}

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, params=None, timeout=None):
            seen["url"] = url
            seen["params"] = params
            return _FakeResp()

    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")
    monkeypatch.setattr(aiohttp, "ClientSession", _FakeSession)
    out = asyncio.run(
        dr_tools.get_edgar_filing_content.ainvoke({"ticker": "aapl", "max_filings": max_filings})
    )
    assert out == "ok"
    return seen["params"]


def test_deep_research_tool_sends_limit(monkeypatch):
    params = _capture_params(monkeypatch, 3)
    assert params == {"limit": 3}


def test_deep_research_tool_caps_limit_at_five(monkeypatch):
    params = _capture_params(monkeypatch, 9)
    assert params["limit"] == 5
    assert "max_filings" not in params


def test_api_docs_document_extraction_error():
    from api_docs import data_responses

    examples = data_responses("edgar_filing_content")[200]["content"]["application/json"]["examples"]
    assert "captured" in examples
    failed = examples["extraction_failed"]["value"]["filings"][0]
    assert failed["extraction_error"] and failed["sections"] == {}
