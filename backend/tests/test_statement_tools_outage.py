"""T-258: a data outage must not read as "no balance sheet / cash flow / income statement".

The HTTP call (requests.get) is monkeypatched; no network.
"""

import pytest
import requests

from ai_engine.agent.tool import ExecutionContext
from ai_engine.agent.tools.financials import BalanceSheetTool, CashflowTool, IncomeStatementTool
from ai_engine.tradingagents.agents.utils import fundamental_data_tools as fdt
from ai_engine.tradingagents.datasources import info_service_client as isc

TOOLS = [
    ("balance_sheet", fdt.get_balance_sheet, BalanceSheetTool, "No balance sheet data available"),
    ("cashflow", fdt.get_cashflow, CashflowTool, "No cash flow data available"),
    ("income_statement", fdt.get_income_statement, IncomeStatementTool, "No income statement data available"),
]


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self._body


@pytest.fixture(autouse=True)
def _service_url(monkeypatch):
    monkeypatch.setenv("INFO_SERVICE_URL", "http://info.test")


def _answer(monkeypatch, fn):
    monkeypatch.setattr(isc.requests, "get", lambda *a, **k: fn())


def _raise(exc):
    def _f():
        raise exc
    return _f


OUTAGES = {
    "http_503": lambda: _Resp(503, {"detail": "provider unavailable"}),
    "timeout": _raise(requests.Timeout("read timed out")),
    "connection": _raise(requests.ConnectionError("refused")),
}


@pytest.mark.parametrize("outage", list(OUTAGES))
@pytest.mark.parametrize("key,lc_tool,chat_tool,no_data", TOOLS)
def test_outage_is_reported_as_outage(monkeypatch, outage, key, lc_tool, chat_tool, no_data):
    _answer(monkeypatch, OUTAGES[outage])
    assert lc_tool.invoke({"ticker": "AAPL"}) == fdt.STATEMENTS_OUTAGE_TEXT

    result = chat_tool().execute(ExecutionContext(), ticker="AAPL")
    assert result.ok is False
    assert result.error["message"] == fdt.STATEMENTS_OUTAGE_TEXT
    assert fdt.STATEMENTS_OUTAGE_TEXT in result.to_str()


NO_DATA = {
    "http_404": lambda key: _Resp(404, {"detail": "Ticker 'ZZZZ' not found."}),
    "no_statement": lambda key: _Resp(200, {"ticker": "ZZZZ", "statements": {}}),
    "empty_reports": lambda key: _Resp(200, {"ticker": "ZZZZ", "statements": {
        key: {"format": "json", "data": {"annualReports": [], "quarterlyReports": []}}}}),
}


@pytest.mark.parametrize("case", list(NO_DATA))
@pytest.mark.parametrize("key,lc_tool,chat_tool,no_data", TOOLS)
def test_real_no_data_keeps_todays_text(monkeypatch, case, key, lc_tool, chat_tool, no_data):
    _answer(monkeypatch, lambda: NO_DATA[case](key))
    assert lc_tool.invoke({"ticker": "ZZZZ"}) == no_data

    result = chat_tool().execute(ExecutionContext(), ticker="ZZZZ")
    assert result.ok is True
    assert result.data == no_data


@pytest.mark.parametrize("key,lc_tool,chat_tool,no_data", TOOLS)
def test_real_statements_pass_through(monkeypatch, key, lc_tool, chat_tool, no_data):
    body = {"statements": {key: {"format": "json", "data": {"annualReports": [{"x": 1}], "quarterlyReports": []}}}}
    _answer(monkeypatch, lambda: _Resp(200, body))
    result = chat_tool().execute(ExecutionContext(), ticker="AAPL")
    assert result.ok is True
    assert '"x": 1' in result.data


@pytest.mark.parametrize("outage", list(OUTAGES))
def test_client_without_flag_still_returns_none(monkeypatch, outage):
    # valuation_tools and other callers rely on None on any error.
    _answer(monkeypatch, OUTAGES[outage])
    assert isc.get_financial_statements("AAPL", statement_type="cashflow") is None


@pytest.mark.parametrize("outage", list(OUTAGES))
def test_client_with_flag_raises_on_outage(monkeypatch, outage):
    _answer(monkeypatch, OUTAGES[outage])
    with pytest.raises(isc.StatementsUnavailable):
        isc.get_financial_statements("AAPL", statement_type="cashflow", raise_on_outage=True)


def test_client_with_flag_returns_none_on_404(monkeypatch):
    _answer(monkeypatch, lambda: _Resp(404, {"detail": "not found"}))
    assert isc.get_financial_statements("ZZZZ", raise_on_outage=True) is None
