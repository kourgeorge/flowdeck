"""
Data API: canonical REST API for raw market data and report access.

Single source of truth for all market/fundamental data. Used by:
- Dashboard UI (via /api/data/*)
- AI agents (via /api/data/*)

All data flows through DataGateway (market, reports, EDGAR sources).
Blocking engine calls run in thread pool (non-blocking event loop).

One module per API section (market_data, fundamentals, news, event_signals,
sec_filings, reports) plus _shared for the helpers they all use. This package
re-exports every name callers and tests used when it was a single module, and
it is the one place to patch: the sections look up `_gateway`, `get_data_gateway`
and `get_share_url` here at call time.
"""

# Same import order as the single-module version, so vendor setup side effects
# (yfinance_setup and friends) run in the order they always did.
import api_docs  # noqa: F401
import api_docs_examples  # noqa: F401
from auth import get_current_user  # noqa: F401
from ai_engine.processing.event import future_events_unavailable  # noqa: F401
from data_layer import get_data_gateway  # noqa: F401
# Unused here since T-380, but test_share_links.py patches data_api.SessionLocal.
from database import SessionLocal  # noqa: F401
import routers._dates  # noqa: F401
import routers._public_report  # noqa: F401
import data_layer.vendors.interface  # noqa: F401
import data_layer.vendors.quote  # noqa: F401
import data_layer.vendors.reddit_utils  # noqa: F401
import data_layer.vendors.yfinance_quotes  # noqa: F401
from services.share_service import get_share_url  # noqa: F401

from fastapi import APIRouter

from routers.data_api._shared import (  # noqa: F401
    _clean_batch_tickers,
    _edgar_or_503,
    _ensure_ticker_exists,
    _fundamentals_or_503,
    _gateway,
    _get_quote_or_503,
    _ticker_not_found_detail,
    logger,
)
from routers.data_api.market_data import (  # noqa: F401
    HISTORICAL_BAD_INTERVAL_EXAMPLE,
    HISTORICAL_BAD_PERIOD_EXAMPLE,
    HISTORICAL_INTERVALS,
    HISTORICAL_PERIODS,
    INDICATORS_BAD_INDICATOR_EXAMPLE,
    MARKET_OVERVIEW_SECTION_TIMEOUT_SEC,
    TICKER_DATA_BAD_DATE_EXAMPLE,
    TICKER_DATA_REVERSED_DATES_EXAMPLE,
    OverviewRange,
    OverviewSection,
    _bad_choice_detail,
    _bad_date_detail,
    data_historical,
    data_indicators,
    data_market_movers,
    data_market_overview,
    data_market_overview_section,
    data_market_rates,
    data_quote,
    data_ticker_data,
    market_data_router,
)
from routers.data_api.fundamentals import (  # noqa: F401
    ChartFreq,
    StatementFreq,
    StatementType,
    data_analyst_recommendations,
    data_company,
    data_company_officers,
    data_extended,
    data_financial_charts,
    data_financial_statements,
    data_fund_info,
    data_fundamentals,
    data_similar_tickers,
    fundamentals_router,
)
from routers.data_api.news import (  # noqa: F401
    GLOBAL_NEWS_BAD_DATE_DETAIL,
    REDDIT_BAD_DATE_DETAIL,
    REDDIT_UNAVAILABLE_DETAIL,
    data_global_news,
    data_news,
    data_news_batch,
    data_news_batch_stream,
    data_reddit_company_social,
    news_router,
)
from routers.data_api.event_signals import (  # noqa: F401
    INSIDER_SENTIMENT_UNAVAILABLE,
    data_deterministic_events,
    data_future_events,
    data_insider_sentiment,
    data_insider_transactions,
    event_signals_router,
)
from routers.data_api.sec_filings import (  # noqa: F401
    data_edgar_filing_content,
    data_edgar_filings,
    sec_filings_router,
)
from routers.data_api.reports import (  # noqa: F401
    ReportsBatchBody,
    _reports_for_viewer,
    data_reports_batch,
    data_reports_ticker,
    data_reports_ticker_dates,
    reports_router,
)

# Split by content rather than one flat "Data API" tag, so Scalar's sidebar shows
# six groups instead of 31 flat entries. Each sub-router carries the full prefix
# itself; this aggregating `router` adds no prefix of its own and no tags=[...]
# override -- FastAPI *appends* route tags to router tags, so a tags=[...] on
# include_router() here would double-group every op. The include order sets the
# path order in the OpenAPI schema.
router = APIRouter()
router.include_router(market_data_router)
router.include_router(fundamentals_router)
router.include_router(news_router)
router.include_router(event_signals_router)
router.include_router(sec_filings_router)
router.include_router(reports_router)
