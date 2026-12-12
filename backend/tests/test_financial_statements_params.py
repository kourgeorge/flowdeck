"""statement_type and freq are fixed values on the statements and charts routes (T-318).

statement_type=income used to answer 200 with empty statements (agents read that as
"this company has no financial statements"), and freq was ignored: every answer held
both annualReports and quarterlyReports.
"""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from data_layer import market
from data_layer.vendors import y_finance
from routers.data_api import router as data_router


def _frame(day: str) -> pd.DataFrame:
    return pd.DataFrame({pd.Timestamp(day): [100.0, 40.0]}, index=["Total Revenue", "Net Income"])


class _FakeTicker:
    info = {"quoteType": "EQUITY", "sharesOutstanding": 1000}

    def __init__(self, *_a, **_k):
        pass

    balance_sheet = cashflow = income_stmt = _frame("2025-09-30")
    quarterly_balance_sheet = quarterly_cashflow = quarterly_income_stmt = _frame("2026-06-30")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", False)
    monkeypatch.setattr(y_finance.yf, "Ticker", _FakeTicker)
    monkeypatch.setattr(y_finance, "get_yf_session", lambda: None)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


@pytest.mark.parametrize(
    "path",
    [
        "/api/data/financial-statements/AAPL?statement_type=income",
        "/api/data/financial-statements/AAPL?freq=weekly",
        "/api/data/financial-charts/AAPL?freq=weekly",
        "/api/data/financial-charts/AAPL?freq=both",
    ],
)
def test_unknown_values_are_422(client, path):
    assert client.get(path).status_code == 422, path


def _lists(client, freq):
    resp = client.get(f"/api/data/financial-statements/AAPL?statement_type=all&freq={freq}")
    assert resp.status_code == 200, resp.text
    statements = resp.json()["statements"]
    assert set(statements) == {"balance_sheet", "cashflow", "income_statement"}
    return [set(s["data"]) for s in statements.values()]


def test_annual_returns_only_annual(client):
    assert _lists(client, "annual") == [{"annualReports"}] * 3


def test_quarterly_returns_only_quarterly(client):
    assert _lists(client, "quarterly") == [{"quarterlyReports"}] * 3


def test_both_returns_both_lists(client):
    resp = client.get("/api/data/financial-statements/AAPL?freq=both")
    data = resp.json()["statements"]["income_statement"]["data"]
    assert data["annualReports"][0]["fiscalDateEnding"] == "2025-09-30"
    assert data["quarterlyReports"][0]["fiscalDateEnding"] == "2026-06-30"


def test_charts_accepts_annual_and_quarterly(client):
    for freq in ("annual", "quarterly"):
        resp = client.get(f"/api/data/financial-charts/AAPL?freq={freq}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["frequency"] == freq
