"""One strict YYYY-MM-DD check shared by the date-taking routes (T-367).

Global news and reddit used a length-10 + strptime check, which let "2026-01- 5" and
full-width digits through to the vendors.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import routers.data_api as data_api
from data_layer import market
from data_layer.vendors import interface, reddit_utils
from routers._dates import is_strict_iso_date
from routers.data_api import router as data_router

LOOSE = "2026-01- 5"


def test_real_date_is_accepted():
    assert is_strict_iso_date("2026-12-13") is True


@pytest.mark.parametrize(
    "value",
    [LOOSE, "2026-1-5", "２０２６-１２-１３", "12/01/2026", "2026-13-45", "", None, 20261213],
)
def test_other_spellings_are_refused(value):
    assert is_strict_iso_date(value) is False


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "DATA_CACHE_ENABLED", False)
    layer = market.MarketDataLayer()
    monkeypatch.setattr(layer, "get_quote", lambda t: {"current_price": 100.0})
    monkeypatch.setattr(data_api, "_gateway", lambda: layer)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


def test_global_news_refuses_loose_date(monkeypatch, client):
    calls = []
    monkeypatch.setitem(interface.VENDOR_METHODS, "get_global_news", {"yfinance": lambda *a, **k: calls.append(a)})
    resp = client.get("/api/data/global-news", params={"curr_date": LOOSE})
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "curr_date must be YYYY-MM-DD"}
    assert calls == []


@pytest.mark.parametrize("field", ["start_date", "end_date"])
def test_reddit_refuses_loose_date(monkeypatch, client, field):
    clients = []
    monkeypatch.setattr(reddit_utils, "get_reddit_client", lambda: clients.append(1))
    params = {"start_date": "2026-12-01", "end_date": "2026-12-12", "search_terms": "AAPL", field: LOOSE}
    resp = client.get("/api/data/reddit-company-social/AAPL", params=params)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "start_date and end_date must be YYYY-MM-DD"}
    assert clients == []
