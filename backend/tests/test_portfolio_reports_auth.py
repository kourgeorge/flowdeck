"""Portfolio Deep Research must authenticate to /api/data/reports/batch and must not
read a failed load (401, network) as "this ticker has no reports"."""

import asyncio
import io
import json
import logging
import urllib.error
import urllib.request

from ai_engine.portfolio_deep_research import graph, tools

KEY = "fd_live_secret_test_key_123"


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _record_calls(monkeypatch, response=None, error=None):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        if error is not None:
            raise error
        return _Resp(json.dumps(response).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return calls


def _env(monkeypatch, key):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://backend.test")
    if key is None:
        monkeypatch.delenv("FLOWDECK_API_KEY", raising=False)
    else:
        monkeypatch.setenv("FLOWDECK_API_KEY", key)


def _load(tickers):
    return asyncio.run(graph.load_existing_reports({"tickers": tickers}, {"configurable": {}}))


def _401():
    return urllib.error.HTTPError("http://backend.test/api/data/reports/batch", 401, "Unauthorized", {}, None)


def test_both_callers_send_bearer_key(monkeypatch):
    _env(monkeypatch, KEY)
    calls = _record_calls(monkeypatch, response={"tickers": {"AAPL": {"report_date": "2026-12-01", "reports": {"market_analyst": {}}}}})

    out = _load(["AAPL"])
    tools.get_latest_reports.invoke({"tickers": "AAPL"})

    assert len(calls) == 2
    for req in calls:
        assert req.get_header("Authorization") == f"Bearer {KEY}"
    assert out["existing_reports"]["AAPL"]["reports"] == {"market_analyst": {}}
    assert not out["existing_reports"]["AAPL"].get("reports_unavailable")


def test_401_flags_tickers_and_notes_it_in_final_output(monkeypatch, caplog):
    _env(monkeypatch, KEY)
    _record_calls(monkeypatch, error=_401())

    with caplog.at_level(logging.DEBUG):
        out = _load(["AAPL", "MSFT"])
        text = tools.get_latest_reports.invoke({"tickers": "AAPL,MSFT"})

    existing = out["existing_reports"]
    for t in ("AAPL", "MSFT"):
        assert existing[t]["reports_unavailable"] is True
        assert "401" in existing[t]["reports_error"]
        # Not a "Failed to fetch" summary that reads like report content.
        assert existing[t]["summary"] == ""
    assert tools.REPORTS_UNAVAILABLE_NOTE in text
    assert "No reports found" not in text

    # deliver adds the note exactly once to the final answer.
    monkeypatch.setattr(
        "ai_engine.watchlist_consulting.html_report.build_html",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no html")),
    )
    result = asyncio.run(
        graph.deliver({"final_answer": "Body.", "tickers": ["AAPL", "MSFT"], "existing_reports": existing}, {"configurable": {}})
    )
    final = result["final_answer"]
    assert final.count(tools.REPORTS_UNAVAILABLE_NOTE) == 1
    assert "AAPL, MSFT" in final
    assert KEY not in final
    assert KEY not in caplog.text


def test_network_error_flags_tickers(monkeypatch):
    _env(monkeypatch, KEY)
    _record_calls(monkeypatch, error=urllib.error.URLError("connection refused"))

    existing = _load(["NVDA"])["existing_reports"]

    assert existing["NVDA"]["reports_unavailable"] is True


def test_no_key_says_so_and_sends_nothing(monkeypatch, caplog):
    _env(monkeypatch, None)
    calls = _record_calls(monkeypatch, response={"tickers": {}})

    with caplog.at_level(logging.WARNING):
        out = _load(["AAPL"])
        text = tools.get_latest_reports.invoke({"tickers": "AAPL"})

    assert calls == []
    assert caplog.text.count(tools.MISSING_API_KEY_NOTE) == 1
    assert text == tools.MISSING_API_KEY_NOTE
    assert out["existing_reports"]["AAPL"]["reports_unavailable"] is True
