from __future__ import annotations

from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.tickers as tickers_module
from routers.tickers import router as tickers_router

app = FastAPI()
app.include_router(tickers_router)


def test_no_quote_leaves_daily_change_empty(monkeypatch):
    # /widgets is a public route (no auth dependency), so no token is needed.
    gw = MagicMock()
    gw.get_quotes_batch.return_value = {}
    gw.get_quote.return_value = None
    gw.get_company_info_batch.return_value = {"ZZZZ": {"name": "No Quote Corp"}}
    gw.get_latest_widget_data_for_tickers.return_value = {}
    monkeypatch.setattr(tickers_module, "get_data_gateway", lambda: gw)

    resp = TestClient(app).get(
        "/api/tickers/widgets",
        params={"tickers": "ZZZZ", "include_events": "false"},
    )

    assert resp.status_code == 200, resp.text
    widget = resp.json()["widgets"][0]
    assert widget["ticker"] == "ZZZZ"
    assert widget["daily_change"] is None
    assert widget["daily_change_percent"] is None
    assert widget["current_price"] == 0.0
    assert widget["market_status"] == "UNKNOWN"
