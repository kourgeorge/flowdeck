"""A quote-service outage is a failed lookup, not "no quote data" (T-400).

get_quote swallowed every error as None, get_ticker_quote turned None into
"No quote data available", and StockQuoteTool wrapped that as ok=True. During a
Yahoo outage (backend 503) chat told the user the ticker had no quote.
"""

from __future__ import annotations

import json

import pytest
import requests

from ai_engine.agent.tool import ExecutionContext
from ai_engine.agent.tools.stock_quote import StockQuoteTool
from ai_engine.tradingagents.agents.utils.core_stock_tools import QUOTE_OUTAGE_TEXT
from ai_engine.tradingagents.datasources import info_service_client as isc


class _Resp:
    def __init__(self, status: int, body=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = {"Content-Type": "application/json"}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)


def _run(monkeypatch, answer):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")

    def fake_get(url, params=None, timeout=None):
        assert "/api/data/quote/AAPL" in url
        return answer()

    monkeypatch.setattr(isc.requests, "get", fake_get)
    return StockQuoteTool().execute(ExecutionContext(), symbol="aapl")


def _raise(exc):
    def answer():
        raise exc
    return answer


@pytest.mark.parametrize(
    "answer",
    [
        lambda: _Resp(503, {"detail": "market data provider unavailable"}),
        _raise(requests.Timeout("read timed out")),
        _raise(requests.ConnectionError("connection refused")),
    ],
    ids=["503", "timeout", "connection_error"],
)
def test_outage_is_a_failed_lookup(monkeypatch, answer):
    result = _run(monkeypatch, answer)
    assert result.ok is False
    assert result.error["code"] == "DATA_UNAVAILABLE"
    assert result.error["message"] == QUOTE_OUTAGE_TEXT
    assert "unavailable" in result.to_str()
    assert "No quote data" not in result.to_str()


def test_unknown_ticker_404_is_a_normal_no_quote_answer(monkeypatch):
    result = _run(monkeypatch, lambda: _Resp(404, {"detail": "not found"}))
    assert result.ok is True
    assert json.loads(result.data) == {
        "ticker": "AAPL",
        "error": "No quote data available from info service",
    }


def test_quote_200_is_ok(monkeypatch):
    quote = {"ticker": "AAPL", "current_price": 190.5}
    result = _run(monkeypatch, lambda: _Resp(200, quote))
    assert result.ok is True
    assert json.loads(result.data) == quote


def test_get_quote_default_still_returns_none_on_outage(monkeypatch):
    # Other callers (trader, valuation tools) did not opt in and keep None.
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: _Resp(503))
    assert isc.get_quote("AAPL", base_url="http://info.test") is None
