"""A bad date or indicator name on ticker-data / indicators answers 422, not a bare 500 (T-392).

Before, the value reached the Yahoo vendor, failed in strptime or the indicator lookup as a
ValueError, and came back as a 500, which info_service_client read as an outage, so the
market analyst was told "the market data provider is unavailable".
"""

from __future__ import annotations

import json

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.data_api as data_api
from ai_engine.processing.numbers import to_finite_float
from ai_engine.tradingagents.datasources import info_service_client as client_mod
from data_layer.vendors.quote import QuoteProviderUnavailable
from data_layer.vendors.y_finance import SUPPORTED_INDICATORS, to_finite_float as legacy_to_finite_float
from routers.data_api import router as data_router


class _FakeYahoo:
    """Stands in for the data gateway; records every vendor call."""

    def __init__(self, outage: bool = False):
        self.outage = outage
        self.calls = []
        self.quote_calls = 0

    def get_quote(self, ticker):
        self.quote_calls += 1
        return {"current_price": 100.0}

    def get_historical(self, ticker, period, interval):
        self.calls.append(("historical", ticker, period, interval))
        return {"ticker": ticker, "data": [{"date": "2026-08-03", "close": 100.0}], "count": 1}

    def get_ticker_data(self, ticker, start_date, end_date):
        self.calls.append(("ticker_data", ticker, start_date, end_date))
        if self.outage:
            raise QuoteProviderUnavailable("yahoo down")
        return "Date,Close\n2026-08-03,100.0\n"

    def get_indicators(self, ticker, indicator, curr_date, look_back_days):
        self.calls.append(("indicators", ticker, indicator, curr_date, look_back_days))
        if self.outage:
            raise QuoteProviderUnavailable("yahoo down")
        return f"## {indicator} values"


def _client(monkeypatch, fake):
    monkeypatch.setattr(data_api, "_gateway", lambda: fake)
    app = FastAPI()
    app.include_router(data_router)
    return TestClient(app)


def test_legacy_yfinance_facade_exports_to_finite_float():
    assert legacy_to_finite_float is to_finite_float


@pytest.mark.parametrize("start_date", ["garbage", "2026-8-1"])
def test_ticker_data_bad_start_date_is_422_without_vendor_call(monkeypatch, start_date):
    fake = _FakeYahoo()
    resp = _client(monkeypatch, fake).get(
        "/api/data/ticker-data/AAPL", params={"start_date": start_date, "end_date": "2026-08-31"}
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "start_date must be YYYY-MM-DD"
    assert fake.calls == []


def test_ticker_data_bad_end_date_is_named(monkeypatch):
    fake = _FakeYahoo()
    resp = _client(monkeypatch, fake).get(
        "/api/data/ticker-data/AAPL", params={"start_date": "2026-08-01", "end_date": "nope"}
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "end_date must be YYYY-MM-DD"
    assert fake.calls == []


def test_ticker_data_start_after_end_is_422(monkeypatch):
    fake = _FakeYahoo()
    resp = _client(monkeypatch, fake).get(
        "/api/data/ticker-data/AAPL", params={"start_date": "2026-08-31", "end_date": "2026-08-01"}
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "start_date must be on or before end_date" in detail
    assert "2026-08-31" in detail and "2026-08-01" in detail
    assert fake.calls == []


def test_ticker_data_equal_dates_reach_gateway(monkeypatch):
    fake = _FakeYahoo()
    resp = _client(monkeypatch, fake).get(
        "/api/data/ticker-data/AAPL", params={"start_date": "2026-08-03", "end_date": "2026-08-03"}
    )
    assert resp.status_code == 200, resp.text
    assert fake.calls == [("ticker_data", "AAPL", "2026-08-03", "2026-08-03")]


def test_indicators_bad_curr_date_is_422(monkeypatch):
    fake = _FakeYahoo()
    resp = _client(monkeypatch, fake).get(
        "/api/data/indicators/AAPL", params={"indicator": "rsi", "curr_date": "garbage"}
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "curr_date must be YYYY-MM-DD"
    assert fake.calls == []


def test_indicators_unknown_name_is_422_listing_supported(monkeypatch):
    fake = _FakeYahoo()
    resp = _client(monkeypatch, fake).get(
        "/api/data/indicators/AAPL", params={"indicator": "notanindicator", "curr_date": "2026-08-19"}
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "notanindicator" in detail
    for name in SUPPORTED_INDICATORS:
        assert name in detail
    assert fake.calls == []


def test_valid_params_still_200(monkeypatch):
    fake = _FakeYahoo()
    client = _client(monkeypatch, fake)
    resp = client.get("/api/data/ticker-data/AAPL", params={"start_date": "2026-08-01", "end_date": "2026-08-31"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"].startswith("Date,Close")
    resp = client.get("/api/data/indicators/AAPL", params={"indicator": "rsi", "curr_date": "2026-08-19"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"] == "## rsi values"
    assert len(fake.calls) == 2


def test_outage_still_503(monkeypatch):
    fake = _FakeYahoo(outage=True)
    client = _client(monkeypatch, fake)
    resp = client.get("/api/data/ticker-data/AAPL", params={"start_date": "2026-08-01", "end_date": "2026-08-31"})
    assert resp.status_code == 503, resp.text
    resp = client.get("/api/data/indicators/AAPL", params={"indicator": "rsi", "curr_date": "2026-08-19"})
    assert resp.status_code == 503, resp.text


@pytest.mark.parametrize(
    "params, name, allowed",
    [
        ({"period": "6m"}, "period", data_api.HISTORICAL_PERIODS),
        ({"period": "1yr"}, "period", data_api.HISTORICAL_PERIODS),
        ({"interval": "1day"}, "interval", data_api.HISTORICAL_INTERVALS),
        ({"interval": "7d"}, "interval", data_api.HISTORICAL_INTERVALS),
    ],
)
def test_historical_unknown_period_or_interval_is_422_listing_allowed(monkeypatch, params, name, allowed):
    # yfinance turns these into an empty table, which used to be a cached 200 count 0 (T-507).
    fake = _FakeYahoo()
    resp = _client(monkeypatch, fake).get("/api/data/historical/AAPL", params=params)
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    bad_value = next(iter(params.values()))
    assert detail.startswith(f"{name} '{bad_value}' is not supported")
    for value in allowed:
        assert value in detail
    assert fake.calls == []
    assert fake.quote_calls == 0


def test_historical_valid_period_and_interval_reach_gateway(monkeypatch):
    fake = _FakeYahoo()
    resp = _client(monkeypatch, fake).get(
        "/api/data/historical/AAPL", params={"period": "6mo", "interval": "1d"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["count"] == 1
    assert fake.calls == [("historical", "AAPL", "6mo", "1d")]


def test_historical_422_examples_in_openapi(monkeypatch):
    spec = _client(monkeypatch, _FakeYahoo()).get("/openapi.json").json()
    examples = spec["paths"]["/api/data/historical/{ticker}"]["get"]["responses"]["422"]["content"][
        "application/json"
    ]["examples"]
    assert examples["bad_period"]["value"]["detail"] == data_api.HISTORICAL_BAD_PERIOD_EXAMPLE
    assert examples["bad_interval"]["value"]["detail"] == data_api.HISTORICAL_BAD_INTERVAL_EXAMPLE


def _http_422(detail: str) -> requests.HTTPError:
    resp = requests.Response()
    resp.status_code = 422
    resp.headers["Content-Type"] = "application/json"
    resp._content = json.dumps({"detail": detail}).encode()
    return requests.HTTPError(response=resp)


def test_client_turns_422_into_bad_parameter_message(monkeypatch):
    detail = "indicator 'notanindicator' is not supported; use one of: rsi, macd"

    def fake_get(*_a, **_k):
        raise _http_422(detail)

    monkeypatch.setattr(client_mod, "_get", fake_get)
    text = client_mod.get_indicators("AAPL", "notanindicator", "2026-08-19", base_url="http://x")
    assert text == f"bad parameter: {detail}"
    assert client_mod.INDICATORS_UNAVAILABLE_TEXT not in text

    text = client_mod.get_ticker_data("AAPL", "garbage", "2026-08-31", base_url="http://x")
    assert text == f"bad parameter: {detail}"
