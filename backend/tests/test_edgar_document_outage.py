"""A failed filing-document download must not read as "no filings" (T-284).

The filing list loaded, but the sec.gov document download hit a 429 / timeout, and
get_filing_content dropped the filing and answered 200 {"filings": [], "error": None},
which the SEC Analyst read as "no filing content".
"""

from __future__ import annotations

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.data_api as data_api
from routers.data_api import router as data_router
from services import edgar_service as es
from services.edgar_service import (
    DOWNLOAD_FAILED_MESSAGE,
    EDGAR_UNAVAILABLE_ERROR,
    EdgarService,
)
from ai_engine.tradingagents.datasources import info_service_client as isc

GOOD_URL = "https://www.sec.gov/Archives/edgar/data/320193/good/aapl-10k.htm"
BAD_URL = "https://www.sec.gov/Archives/edgar/data/320193/bad/aapl-10k.htm"
EXHIBIT_URL = "https://www.sec.gov/Archives/edgar/data/320193/good/ex99.htm"
HTML = "<html><body><p>" + ("Annual report narrative. " * 50) + "</p></body></html>"
SECTIONS = {k: f"{k} text" for k in es.SECTION_KEYS}


def _filing(url, acc, form="10-K"):
    return {"form": form, "filing_date": "2026-10-30", "accession_number": acc, "url": url}


class _Resp:
    def __init__(self, text="", status=200):
        self.text = text
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} Client Error for url: x", response=self
            )


def _raise_timeout():
    raise requests.exceptions.ReadTimeout("read timed out")


def _raise_conn():
    raise requests.exceptions.ConnectionError("connection reset")


def _return_429():
    return _Resp(status=429)


FAILURES = [_raise_timeout, _return_429, _raise_conn]
FAILURE_IDS = ["read_timeout", "http_429", "connection_error"]


def _service(monkeypatch, filings, get):
    svc = EdgarService()
    monkeypatch.setattr(svc, "_throttle", lambda: None)
    monkeypatch.setattr(
        svc, "get_filings", lambda t: {"filings": [dict(f) for f in filings], "cik": "320193", "error": None}
    )
    monkeypatch.setattr(svc, "_extract_sections_sec2md", lambda *a, **k: dict(SECTIONS))
    monkeypatch.setattr(requests, "get", lambda url, *a, **k: get(url))
    return svc


def _failing(fail, ok_urls=(GOOD_URL,)):
    def get(url):
        if url in ok_urls:
            return _Resp(HTML)
        return fail()
    return get


@pytest.mark.parametrize("fail", FAILURES, ids=FAILURE_IDS)
@pytest.mark.parametrize("raw", [False, True], ids=["sections", "raw"])
def test_failed_download_is_unavailable(monkeypatch, fail, raw):
    svc = _service(monkeypatch, [_filing(BAD_URL, "acc-bad")], _failing(fail))
    out = svc.get_filing_content("AAPL", raw=raw)
    assert out["unavailable"] is True
    assert out["error"] == EDGAR_UNAVAILABLE_ERROR
    assert out["filings"] == []
    assert not svc._extraction_cache


@pytest.mark.parametrize("fail", FAILURES, ids=FAILURE_IDS)
def test_route_answers_503(monkeypatch, fail):
    svc = _service(monkeypatch, [_filing(BAD_URL, "acc-bad")], _failing(fail))

    class _Gateway:
        def get_edgar_filing_content(self, ticker, form=None, limit=1, raw=False, accession=None):
            return svc.get_filing_content(ticker, form=form, limit=limit, raw=raw, accession=accession)

        def get_quote(self, ticker):
            return {"current_price": 100.0}

    monkeypatch.setattr(data_api, "_gateway", lambda: _Gateway())
    app = FastAPI()
    app.include_router(data_router)
    resp = TestClient(app).get("/api/data/edgar-filing-content/AAPL")
    assert resp.status_code == 503
    assert resp.headers.get("Retry-After")
    assert "temporarily unavailable" in resp.json()["detail"].lower()


@pytest.mark.parametrize("raw", [False, True], ids=["sections", "raw"])
def test_one_ok_one_failed_keeps_good_and_flags_failed(monkeypatch, raw):
    filings = [_filing(GOOD_URL, "acc-good"), _filing(BAD_URL, "acc-bad")]
    svc = _service(monkeypatch, filings, _failing(_return_429))
    out = svc.get_filing_content("AAPL", limit=2, raw=raw)
    assert out["error"] is None
    assert not out.get("unavailable")
    good, bad = out["filings"]
    assert good["accession_number"] == "acc-good" and not good.get("download_error")
    assert bad["accession_number"] == "acc-bad"
    assert bad["download_error"] == DOWNLOAD_FAILED_MESSAGE
    if not raw:
        # Only the good filing is cached; the failed one is retried next time.
        assert list(svc._extraction_cache) == [("AAPL", "10-K", "acc-good")]


def test_failed_exhibit_after_good_primary_keeps_filing(monkeypatch):
    svc = _service(monkeypatch, [_filing(GOOD_URL, "acc-good", form="6-K")], _failing(_raise_timeout))
    monkeypatch.setattr(svc, "_fetch_exhibit_urls", lambda cik, acc: [EXHIBIT_URL])
    out = svc.get_filing_content("AAPL", form="6-K", raw=True)
    assert out["error"] is None
    assert len(out["filings"]) == 1
    assert not out["filings"][0].get("download_error")
    assert out["filings"][0]["text"]


def test_failed_exhibit_index_after_good_primary_keeps_filing(monkeypatch):
    # The exhibit index itself (-index-headers.html) is the failed download here.
    svc = _service(monkeypatch, [_filing(GOOD_URL, "acc-good", form="6-K")], _failing(_return_429))
    out = svc.get_filing_content("AAPL", form="6-K", raw=True)
    assert out["error"] is None and len(out["filings"]) == 1


@pytest.mark.parametrize("resp", [_Resp(""), _Resp(status=404)], ids=["empty_body", "http_404"])
@pytest.mark.parametrize("raw", [False, True], ids=["sections", "raw"])
def test_real_empty_document_keeps_todays_answer(monkeypatch, resp, raw):
    svc = _service(monkeypatch, [_filing(BAD_URL, "acc-empty")], lambda url: resp)
    out = svc.get_filing_content("AAPL", raw=raw)
    assert out == {"filings": [], "error": None}


def test_client_shows_download_error_as_not_loaded(monkeypatch):
    data = {
        "filings": [
            {"form": "10-K", "filing_date": "2026-10-30", "sections": SECTIONS},
            {"form": "10-K", "filing_date": "2025-10-30", "sections": {}, "download_error": DOWNLOAD_FAILED_MESSAGE},
        ],
        "error": None,
    }
    monkeypatch.setattr(isc, "_get", lambda *a, **k: data)
    text = isc.get_edgar_filing_content("AAPL", base_url="http://info")
    assert "2025-10-30: This filing could not be loaded right now" in text
    assert "risk_factors text" in text


def test_client_all_download_errors_is_an_error_output(monkeypatch):
    from ai_engine.tradingagents.agents.utils.resource_extraction import _is_error_output

    data = {"filings": [{"form": "10-K", "filing_date": "2026-10-30", "download_error": DOWNLOAD_FAILED_MESSAGE}]}
    monkeypatch.setattr(isc, "_get", lambda *a, **k: data)
    text = isc.get_edgar_filing_content("AAPL", base_url="http://info")
    assert "could not be loaded right now" in text
    assert _is_error_output(text)
    full = isc.get_edgar_full_text("AAPL", base_url="http://info")
    assert full["error"] and full["text"] == ""


def test_client_empty_list_keeps_its_text(monkeypatch):
    monkeypatch.setattr(isc, "_get", lambda *a, **k: {"filings": [], "error": None})
    assert isc.get_edgar_filing_content("AAPL", base_url="http://info") == (
        "No EDGAR filing content available for AAPL."
    )
