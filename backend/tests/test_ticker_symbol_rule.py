"""One ticker-symbol rule (api_docs.TICKER_PATTERN) shared by analyses/start,
subscriptions and the ticker list routes.

It used to be copied in each router; if one copy drifted, users could subscribe
to tickers they can't analyse.
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app_services
import database
from api_docs import TICKER_LIST_RESPONSES, TICKER_PATTERN, is_valid_ticker
from auth import get_current_user


@pytest.mark.parametrize("ticker", ["AAPL", "BRK.B", "^GSPC", "EURUSD=X", "A" * 32])
def test_accepts_real_symbols(ticker):
    assert is_valid_ticker(ticker)


@pytest.mark.parametrize("ticker", ["<SCRIPT>", "A B", "A" * 33, ""])
def test_rejects_junk(ticker):
    assert not is_valid_ticker(ticker)


def test_docs_built_from_the_pattern():
    assert TICKER_PATTERN in TICKER_LIST_RESPONSES[422]["description"]


def test_analyses_start_rejects_bad_symbol_with_422(monkeypatch):
    from routers import analyses

    service = Mock()
    gateway = Mock()
    monkeypatch.setattr(app_services, "get_analysis_service", lambda: service)
    monkeypatch.setattr(analyses, "get_data_gateway", lambda: gateway)
    app = FastAPI()
    app.include_router(analyses.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="t@example.com")
    app.dependency_overrides[database.get_db] = lambda: None

    resp = TestClient(app).post("/api/analyses/start", json={"ticker": "<SCRIPT>"})

    assert resp.status_code == 422
    assert resp.json() == {"detail": "Invalid ticker symbol"}
    gateway.get_quote.assert_not_called()
    service.start_analysis.assert_not_called()
