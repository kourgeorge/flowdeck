"""routers/data_api was one 1177-line module; T-530 split it into a package with one
module per API section. These tests pin what the split must not change: the public
/api/data surface (paths, order, tags, documented responses) and the patch points
the rest of the suite relies on.
"""

import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main
from api_docs import build_public_openapi
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.data_api as data_api


# Taken from build_public_openapi(main.app) on the single-module version, in the
# order the schema lists them (sections are included Market Data first, Reports last).
EXPECTED_DATA_OPERATIONS = [
    ("get", "/api/data/quote/{ticker}", "Market Data", ["200", "404", "422", "503"]),
    ("get", "/api/data/market-rates", "Market Data", ["200"]),
    ("get", "/api/data/market-movers", "Market Data", ["200", "422", "503"]),
    ("get", "/api/data/market-overview", "Market Data", ["200", "422", "503"]),
    ("get", "/api/data/market-overview/section", "Market Data", ["200", "422", "503", "504"]),
    ("get", "/api/data/historical/{ticker}", "Market Data", ["200", "404", "422", "503"]),
    ("get", "/api/data/ticker-data/{ticker}", "Market Data", ["200", "404", "422", "503"]),
    ("get", "/api/data/indicators/{ticker}", "Market Data", ["200", "404", "422", "503"]),
    ("get", "/api/data/company/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/extended-info/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/fund-info/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/fundamentals/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/financial-statements/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/financial-charts/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/analyst-recommendations/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/similar-tickers/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/company-officers/{ticker}", "Fundamentals", ["200", "404", "422", "503"]),
    ("get", "/api/data/news", "News", ["200", "404", "422", "503"]),
    ("get", "/api/data/news/batch", "News", ["200", "422"]),
    ("get", "/api/data/news/batch/stream", "News", ["200", "422"]),
    ("get", "/api/data/global-news", "News", ["200", "422", "503"]),
    ("get", "/api/data/reddit-company-social/{ticker}", "News", ["200", "404", "422", "503"]),
    ("get", "/api/data/insider-transactions/{ticker}", "Event Signals", ["200", "404", "422", "503"]),
    ("get", "/api/data/insider-sentiment/{ticker}", "Event Signals", ["200", "422", "503"]),
    ("get", "/api/data/events/{ticker}", "Event Signals", ["200", "404", "422", "503"]),
    ("get", "/api/data/future-events/{ticker}", "Event Signals", ["200", "404", "422", "503"]),
    ("get", "/api/data/edgar-filings/{ticker}", "SEC Filings", ["200", "404", "422", "503"]),
    ("get", "/api/data/edgar-filing-content/{ticker}", "SEC Filings", ["200", "404", "422", "503"]),
    ("get", "/api/data/reports/{ticker}", "Reports", ["200", "400", "401", "404", "422"]),
    ("get", "/api/data/reports/{ticker}/dates", "Reports", ["200", "401", "422"]),
    ("post", "/api/data/reports/batch", "Reports", ["200", "401", "422"]),
]


def test_public_openapi_data_paths_and_responses_unchanged_by_split():
    spec = build_public_openapi(main.app)
    actual = [
        (method, path, op["tags"][0], sorted(op["responses"]))
        for path, ops in spec["paths"].items()
        if path.startswith("/api/data")
        for method, op in ops.items()
        if method != "parameters"
    ]
    assert actual == EXPECTED_DATA_OPERATIONS


def test_each_section_module_owns_only_its_tag():
    from routers.data_api import (
        event_signals,
        fundamentals,
        market_data,
        news,
        reports,
        sec_filings,
    )

    by_tag = {}
    for _, path, tag, _ in EXPECTED_DATA_OPERATIONS:
        by_tag.setdefault(tag, []).append(path)
    sections = {
        "Market Data": market_data.market_data_router,
        "Fundamentals": fundamentals.fundamentals_router,
        "News": news.news_router,
        "Event Signals": event_signals.event_signals_router,
        "SEC Filings": sec_filings.sec_filings_router,
        "Reports": reports.reports_router,
    }
    for tag, section_router in sections.items():
        assert [r.path for r in section_router.routes] == by_tag[tag], tag


def test_patching_the_package_gateway_reaches_the_section_modules(monkeypatch):
    # Most data tests patch routers.data_api._gateway or .get_data_gateway; after the
    # split those names live in _shared, so the sections must look them up on the
    # package at call time or the patches would silently stop applying.
    class _Gateway:
        def get_quote(self, ticker):
            return {"ticker": ticker}

        def get_company_info(self, ticker):
            return {"name": "patched " + ticker}

    monkeypatch.setattr(data_api, "get_data_gateway", lambda: _Gateway())
    app = FastAPI()
    app.include_router(data_api.router)
    client = TestClient(app)
    assert client.get("/api/data/company/AAPL").json() == {"name": "patched AAPL"}

    monkeypatch.setattr(data_api, "_gateway", lambda: _Gateway())
    monkeypatch.setattr(data_api, "get_data_gateway", lambda: None)
    assert client.get("/api/data/quote/MSFT").json() == {"ticker": "MSFT"}
