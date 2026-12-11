"""sec.gov down must not read as "Ticker not found" or drop the SEC Analyst (T-283).

With requests.get raising ConnectTimeout, a cold ticker map came back as "Ticker not
found in SEC EDGAR", the API served that as 200 and a paid analysis removed the SEC
Analyst as if the company had no filings.
"""

from __future__ import annotations

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import data_layer
import routers.data_api as data_api
from routers.data_api import router as data_router
from services import analysis_service
from services.edgar_service import EDGAR_UNAVAILABLE_ERROR, EdgarService

TICKER_MAP = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}
SUBMISSIONS = {
    "name": "Apple Inc.",
    "filings": {
        "recent": {
            "form": ["10-K"],
            "filingDate": ["2026-10-30"],
            "accessionNumber": ["0000320193-26-000100"],
            "primaryDocument": ["aapl-20260927.htm"],
        }
    },
}


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _fake_get(ticker_map_ok=True, submissions_ok=True):
    def get(url, *a, **k):
        if "company_tickers" in url:
            if not ticker_map_ok:
                raise requests.exceptions.ConnectTimeout("sec.gov timed out")
            return _Resp(TICKER_MAP)
        if not submissions_ok:
            raise requests.exceptions.ConnectTimeout("sec.gov timed out")
        return _Resp(SUBMISSIONS)
    return get


def _service(monkeypatch, **kw):
    monkeypatch.setattr(requests, "get", _fake_get(**kw))
    svc = EdgarService()
    monkeypatch.setattr(svc, "_throttle", lambda: None)
    return svc


def test_ticker_map_outage_is_unavailable_not_not_found(monkeypatch):
    svc = _service(monkeypatch, ticker_map_ok=False)
    result = svc.get_filings("AAPL")
    assert result["error"] == EDGAR_UNAVAILABLE_ERROR
    assert result["unavailable"] is True
    assert "not found" not in result["error"].lower()
    # Not cached: once sec.gov is back the same service resolves the ticker.
    monkeypatch.setattr(requests, "get", _fake_get())
    ok = svc.get_filings("AAPL")
    assert ok["error"] is None and ok["filings"]


def test_loaded_map_without_ticker_is_still_not_found(monkeypatch):
    svc = _service(monkeypatch)
    result = svc.get_filings("ZZZZ")
    assert result["error"] == "Ticker not found in SEC EDGAR"
    assert result["unavailable"] is False


def test_submissions_outage_is_unavailable(monkeypatch):
    svc = _service(monkeypatch, submissions_ok=False)
    result = svc.get_filings("AAPL")
    assert result["unavailable"] is True
    content = svc.get_filing_content("AAPL")
    assert content["unavailable"] is True


class _Gateway:
    def __init__(self, svc):
        self._svc = svc

    def get_edgar_filings(self, ticker):
        return self._svc.get_filings(ticker)

    def get_edgar_filing_content(self, ticker, form=None, limit=1, raw=False, accession=None):
        return self._svc.get_filing_content(ticker, form=form, limit=limit, raw=raw, accession=accession)

    def get_quote(self, ticker):
        return {"current_price": 100.0}


def test_has_sec_data_true_on_outage(monkeypatch):
    svc = _service(monkeypatch, ticker_map_ok=False)
    monkeypatch.setattr(data_layer, "get_data_gateway", lambda: _Gateway(svc))
    assert analysis_service._has_sec_data("AAPL") is True


def test_has_sec_data_true_when_gateway_raises(monkeypatch):
    def boom():
        raise ConnectionError("down")
    monkeypatch.setattr(data_layer, "get_data_gateway", boom)
    assert analysis_service._has_sec_data("AAPL") is True


def test_has_sec_data_false_for_non_filer(monkeypatch):
    svc = _service(monkeypatch)
    monkeypatch.setattr(data_layer, "get_data_gateway", lambda: _Gateway(svc))
    assert analysis_service._has_sec_data("ZZZZ") is False
    assert analysis_service._has_sec_data("AAPL") is True


def _client(monkeypatch, **kw):
    svc = _service(monkeypatch, **kw)
    monkeypatch.setattr(data_api, "_gateway", lambda: _Gateway(svc))
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


@pytest.mark.parametrize("path", ["/api/data/edgar-filings/AAPL", "/api/data/edgar-filing-content/AAPL"])
def test_edgar_routes_answer_503_on_outage(monkeypatch, path):
    client = _client(monkeypatch, ticker_map_ok=False)
    resp = client.get(path)
    assert resp.status_code == 503
    assert resp.headers.get("Retry-After")
    assert "not found" not in resp.json()["detail"].lower()


def test_edgar_filings_non_filer_keeps_todays_answer(monkeypatch):
    client = _client(monkeypatch)
    resp = client.get("/api/data/edgar-filings/ZZZZ")
    assert resp.status_code == 200
    assert resp.json()["error"] == "Ticker not found in SEC EDGAR"
