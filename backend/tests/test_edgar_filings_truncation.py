"""get_filings must say when the 6-K list was cut at its cap (T-503).

It keeps only the newest 20 6-Ks, so the Ticker page counted at most 20 filings
since an older report on a heavy 6-K filer (TSMC has 26+ in six months) and showed
that as exact. truncated_forms tells callers the list was cut and from which date.
"""

from __future__ import annotations

from datetime import date, timedelta

import requests

from services.edgar_service import FORM_LIST_CAPS, EdgarService

TICKER_MAP = {"0": {"cik_str": 1046179, "ticker": "TSM", "title": "TSMC"}}


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _submissions(six_k_count: int):
    # Newest first, like SEC's `recent` block: one 6-K a day back from 2026-12-01,
    # plus a 20-F that must never be capped.
    start = date(2026, 12, 1)
    dates = [(start - timedelta(days=i)).isoformat() for i in range(six_k_count)]
    forms = ["6-K"] * six_k_count + ["20-F"]
    dates = dates + ["2026-04-20"]
    accs = [f"0001046179-26-{i:06d}" for i in range(len(forms))]
    docs = [f"doc{i}.htm" for i in range(len(forms))]
    return {
        "name": "TSMC",
        "filings": {
            "recent": {
                "form": forms,
                "filingDate": dates,
                "accessionNumber": accs,
                "primaryDocument": docs,
            }
        },
    }


def _service(monkeypatch, six_k_count):
    subs = _submissions(six_k_count)

    def get(url, *a, **k):
        if "company_tickers" in url:
            return _Resp(TICKER_MAP)
        return _Resp(subs)

    monkeypatch.setattr(requests, "get", get)
    svc = EdgarService()
    monkeypatch.setattr(svc, "_throttle", lambda: None)
    return svc


def test_more_6ks_than_cap_sets_truncated_forms_with_oldest_kept_date(monkeypatch):
    cap = FORM_LIST_CAPS["6-K"]
    result = _service(monkeypatch, cap + 6).get_filings("TSM")
    six_ks = [f for f in result["filings"] if f["form"] == "6-K"]
    assert len(six_ks) == cap
    oldest = min(f["filing_date"] for f in six_ks)
    # 20 kept, one a day back from 2026-12-01: the oldest kept is 2026-11-12.
    assert oldest == "2026-11-12"
    assert result["truncated_forms"] == {"6-K": oldest}
    # The 20-F is past all the cut 6-Ks in SEC's list and must still be kept.
    assert any(f["form"] == "20-F" for f in result["filings"])


def test_exactly_cap_6ks_is_not_truncated(monkeypatch):
    result = _service(monkeypatch, FORM_LIST_CAPS["6-K"]).get_filings("TSM")
    assert len([f for f in result["filings"] if f["form"] == "6-K"]) == 20
    assert "truncated_forms" not in result


def test_few_6ks_is_not_truncated(monkeypatch):
    result = _service(monkeypatch, 3).get_filings("TSM")
    assert len(result["filings"]) == 4
    assert "truncated_forms" not in result
