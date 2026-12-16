"""
Data API: canonical REST API for raw market data and report access.

Single source of truth for all market/fundamental data. Used by:
- Dashboard UI (via /api/data/*)
- AI agents (via /api/data/*)

All data flows through DataGateway (market, reports, EDGAR sources).
Blocking engine calls run in thread pool (non-blocking event loop).
"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Dict, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import List, Literal, Optional

from api_docs import (
    BATCH_TICKER_MAX,
    BATCH_TICKER_RESPONSES,
    EDGAR_503_RESPONSES,
    ERR_400_REPORT_DATE,
    ERR_503_PROVIDER,
    ERR_404_REPORT_RUN,
    ERR_504_SECTION,
    data_responses,
    edgar_unavailable_error,
    global_news_unavailable_error,
    is_valid_ticker,
    quote_provider_unavailable_error,
    upstream_unavailable_error,
)
from api_docs_examples import EXAMPLES as _EVENTS_EXAMPLES
from auth import get_current_user
from ai_engine.processing.event import future_events_unavailable
from data_layer import get_data_gateway
# Unused here since T-380, but test_share_links.py patches data_api.SessionLocal.
from database import SessionLocal  # noqa: F401
from routers._dates import is_strict_iso_date
from routers._public_report import public_reports, viewer_is_admin
from data_layer.vendors.interface import NewsProviderUnavailable
from data_layer.vendors.quote import QuoteProviderUnavailable
from data_layer.vendors.reddit_utils import RedditUnavailable
from data_layer.vendors.yfinance_quotes import SUPPORTED_INDICATORS
from services.share_service import get_share_url

logger = logging.getLogger(__name__)


class ReportsBatchBody(BaseModel):
    tickers: List[str] = []


# Split by content rather than one flat "Data API" tag, so Scalar's sidebar shows
# six groups instead of 31 flat entries. Each sub-router carries the full prefix
# itself; the aggregating `router` at the bottom of this file adds no prefix of
# its own and no tags=[...] override -- FastAPI *appends* route tags to router
# tags, so a tags=[...] on include_router() here would double-group every op.
market_data_router = APIRouter(prefix="/api/data", tags=["Market Data"])
fundamentals_router = APIRouter(prefix="/api/data", tags=["Fundamentals"])
news_router = APIRouter(prefix="/api/data", tags=["News"])
event_signals_router = APIRouter(prefix="/api/data", tags=["Event Signals"])
sec_filings_router = APIRouter(prefix="/api/data", tags=["SEC Filings"])
reports_router = APIRouter(prefix="/api/data", tags=["Reports"])


def _gateway():
    return get_data_gateway()


def _clean_batch_tickers(raw_items) -> List[str]:
    """Strip, upper-case, drop blanks and repeats, then check symbols and the cap.

    The batch routes used to slice to the first 50 and answer 200, so ticker 51+
    was missing with no sign (not even the empty entry the docs promise). Same
    rules as routers/tickers.py:_parse_ticker_list, with a cap of BATCH_TICKER_MAX.
    """
    result: List[str] = []
    seen: set = set()
    for raw in raw_items:
        ticker = str(raw if raw is not None else "").strip().upper()
        if not ticker or ticker in seen:
            continue
        if not is_valid_ticker(ticker):
            # Echo at most 32 chars so a huge junk item can't bloat the error.
            raise HTTPException(status_code=422, detail=f"Invalid ticker symbol: {ticker[:32]!r}")
        seen.add(ticker)
        result.append(ticker)
        if len(result) > BATCH_TICKER_MAX:
            raise HTTPException(
                status_code=422,
                detail=f"At most {BATCH_TICKER_MAX} tickers per request",
            )
    return result


def _ticker_not_found_detail(ticker: str) -> str:
    """Standard 404 detail when a ticker does not exist (quote/data not found)."""
    return f"Ticker '{ticker}' not found. Check the symbol and try again."


async def _get_quote_or_503(ticker: str):
    # A Yahoo outage is not a missing ticker: answering 404 made agents drop real symbols
    # like AAPL instead of retrying (T-203).
    try:
        return await asyncio.to_thread(_gateway().get_quote, ticker)
    except QuoteProviderUnavailable:
        raise quote_provider_unavailable_error()


async def _fundamentals_or_503(fn, *args, **kwargs):
    # Yahoo down while fetching fundamentals/statements/charts (T-211) or analyst
    # recommendations/insider transactions (T-264) or the company profile / extended
    # info / similar tickers (T-275) raises a subclass of
    # QuoteProviderUnavailable. Answer the same retryable 503 as the quote, not a
    # 200 with empty data that callers read as "this company has no financials".
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except QuoteProviderUnavailable:
        raise quote_provider_unavailable_error()


def _edgar_or_503(result: Dict[str, Any]) -> Dict[str, Any]:
    # sec.gov down used to come back as a 200 "Ticker not found in SEC EDGAR", which
    # callers read as "this company does not file with the SEC" (T-283). A real
    # not-found keeps today's 200 with that error.
    if isinstance(result, dict) and result.get("unavailable"):
        raise edgar_unavailable_error()
    return result


async def _ensure_ticker_exists(ticker: str) -> None:
    """Raise 404 with standard detail if the ticker has no quote (does not exist),
    or 503 if the quote provider could not be reached."""
    t = ticker.upper()
    quote = await _get_quote_or_503(t)
    if quote is None:
        raise HTTPException(status_code=404, detail=_ticker_not_found_detail(t))


@market_data_router.get(
    "/quote/{ticker}",
    summary="Current quote",
    response_description="Latest price, bid/ask, day range, and 52-week range.",
    responses=data_responses("quote"),
)
async def data_quote(ticker: str):
    """Get current market quote for a ticker."""
    result = await _get_quote_or_503(ticker)
    if result is None:
        raise HTTPException(status_code=404, detail=_ticker_not_found_detail(ticker))
    return result


@market_data_router.get(
    "/market-rates",
    summary="Treasury rates",
    response_description=(
        "Treasury yields and risk-free rate from FRED, used for WACC/DCF. "
        "A yield FRED did not return is null; `source` is FRED, partial or unavailable."
    ),
    responses=data_responses("market_rates", ticker_404=False),
)
async def data_market_rates():
    """
    Get current market rates including treasury yields and risk-free rate from FRED.
    
    Returns treasury rates used for valuation models (WACC, DCF). Any yield
    FRED did not return is null, never a guess or a copy of another maturity;
    `field_sources` says where each value came from. A full FRED result is
    cached for 24 hours, a partial or failed one for about 15 minutes.
    """
    return await asyncio.to_thread(_gateway().get_market_rates)


@market_data_router.get(
    "/market-movers",
    summary="Daily gainers and losers",
    response_description="Top gainers and losers (US market) from the Yahoo Finance Screener.",
    responses=data_responses("market_movers", ticker_404=False),
)
async def data_market_movers(
    count: int = Query(8, ge=1, le=100, description="Number of gainers and losers to return (each)"),
):
    """Get daily top gainers and losers (US market) from Yahoo Finance via yahooquery Screener."""
    # 503 on a Yahoo outage (T-282): empty lists as a 200 read as "no movers today".
    return await _fundamentals_or_503(_gateway().get_daily_market_movers, count)


# Typed so FastAPI answers 422 naming the allowed values (T-402). range used to be
# swapped for "1d" in the data layer, so range=1y came back as one-day moves in a
# normal 200, and an unknown section raised a ValueError that surfaced as a bare 500.
OverviewRange = Literal["1d", "1w", "1mo", "3mo", "6mo", "ytd"]
OverviewSection = Literal["indices", "sectors", "regions", "commodities"]


@market_data_router.get(
    "/market-overview",
    summary="Market overview",
    response_description="US indices, sectors, regional ETFs, and commodities with price and change.",
    responses=data_responses("market_overview", ticker_404=False),
)
async def data_market_overview(
    limit_indices: int = Query(6, ge=1, le=100),
    offset_indices: int = Query(0, ge=0),
    limit_sectors: int = Query(10, ge=1, le=100),
    offset_sectors: int = Query(0, ge=0),
    limit_regions: int = Query(8, ge=1, le=100),
    offset_regions: int = Query(0, ge=0),
    limit_commodities: int = Query(12, ge=1, le=100),
    offset_commodities: int = Query(0, ge=0),
    range_: OverviewRange = Query("1d", alias="range", description="1d, 1w, 1mo, 3mo, 6mo, ytd"),
) -> Dict[str, Any]:
    """Get market overview: US indices, sectors, regional ETFs, and commodities with price and change. Pagination per group. range: 1d, 1w, 1mo, 3mo, 6mo, ytd."""
    gw = _gateway()
    # 503 on a Yahoo outage (T-290): an all-blank overview as a 200 reads as "no prices".
    return await _fundamentals_or_503(
        gw.get_market_overview,
        limit_indices,
        offset_indices,
        limit_sectors,
        offset_sectors,
        limit_regions,
        offset_regions,
        limit_commodities,
        offset_commodities,
        range_,
    )


# Max time for section overview (regions/1w with many tickers can be slow or hang on Yahoo).
MARKET_OVERVIEW_SECTION_TIMEOUT_SEC = 90


@market_data_router.get(
    "/market-overview/section",
    summary="Market overview (single section)",
    response_description="One section (indices, sectors, regions, or commodities) with price and change.",
    responses=data_responses(
        "market_overview_section",
        ticker_404=False,
        extra={504: {"content": {"application/json": {"example": ERR_504_SECTION}}}},
    ),
)
async def data_market_overview_section(
    section: OverviewSection = Query(
        ...,
        description="Section to fetch: indices | sectors | regions | commodities",
    ),
    limit: int = Query(6, ge=1, le=100),
    offset: int = Query(0, ge=0),
    range_: OverviewRange = Query("1d", alias="range", description="1d, 1w, 1mo, 3mo, 6mo, ytd"),
):
    """
    Get a single section of the market overview (indices, sectors, regions, commodities).

    Returns a compact payload:
    {
      \"section\": \"indices\" | \"sectors\" | \"regions\" | \"commodities\",
      \"items\": [...],
      \"total\": int
    }
    """
    logger.info("Market overview section requested: section=%s range=%s limit=%s offset=%s", section, range_, limit, offset)
    gw = _gateway()
    try:
        return await asyncio.wait_for(
            _fundamentals_or_503(
                gw.get_market_overview_section,
                section,
                limit,
                offset,
                range_,
            ),
            timeout=MARKET_OVERVIEW_SECTION_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=504,
            detail=f"Market overview section request timed out after {MARKET_OVERVIEW_SECTION_TIMEOUT_SEC}s. Try a different range or retry.",
        )


@news_router.get(
    "/news",
    summary="Ticker news",
    response_description="News articles for a ticker.",
    responses=data_responses("news"),
)
async def data_news(
    ticker: str = Query(..., description="Ticker symbol"),
    lookback_days: int = Query(7, ge=1, le=90, description="Days to look back"),
):
    """Get news articles for a ticker."""
    await _ensure_ticker_exists(ticker)
    gw = _gateway()
    return await asyncio.to_thread(
        lambda: gw.get_news(ticker, lookback_days=lookback_days)
    )


@news_router.get(
    "/news/batch",
    summary="News for multiple tickers",
    response_description="Merged, deduped news across all requested tickers; each article carries a 'tickers' list.",
    responses=data_responses("news_batch", ticker_404=False, extra=BATCH_TICKER_RESPONSES),
)
async def data_news_batch(
    tickers: str = Query(..., description="Comma-separated ticker symbols (at most 50 after removing blanks and repeats; each must match [A-Z0-9.^=-]{1,32}, else 422)"),
    lookback_days: int = Query(7, ge=1, le=90, description="Days to look back"),
):
    """Get merged, deduped news for multiple tickers in one request. Each article has a 'tickers' list."""
    tickers_list = _clean_batch_tickers(tickers.split(","))
    if not tickers_list:
        return {"articles": [], "count": 0}
    gw = _gateway()
    return await asyncio.to_thread(
        lambda: gw.get_news_batch(tickers_list, lookback_days=lookback_days)
    )


@news_router.get(
    "/news/batch/stream",
    summary="News for multiple tickers (streamed)",
    response_description="NDJSON, one JSON object per line as each ticker's news completes; final line carries completed: true.",
    responses={
        200: {
            "description": (
                "`application/x-ndjson`, not JSON -- one object per line, no `data:` prefix, "
                "as each ticker's news completes. The final line carries `completed: true`."
            ),
            "content": {
                "application/x-ndjson": {
                    "schema": {"type": "string"},
                    "example": (
                        '{"articles": [{"uuid": "...", "tickers": ["AAPL"]}], "count": 1, '
                        '"total_articles": 1, "completed_tickers": 1, "total_tickers": 2, "completed": false}\n'
                        '{"articles": [], "count": 0, "total_articles": 1, "completed_tickers": 2, '
                        '"total_tickers": 2, "completed": true}\n'
                    ),
                }
            },
        },
        **BATCH_TICKER_RESPONSES,
    },
)
async def data_news_batch_stream(
    tickers: str = Query(..., description="Comma-separated ticker symbols (at most 50 after removing blanks and repeats; each must match [A-Z0-9.^=-]{1,32}, else 422)"),
    lookback_days: int = Query(7, ge=1, le=90, description="Days to look back"),
):
    """
    Stream news for multiple tickers as they become available.
    Returns newline-delimited JSON (NDJSON) with progressive updates.
    Each line is a JSON object with articles from completed tickers.
    """
    # Checked before the stream starts, so a bad list is a real 422, not a 200 stream.
    tickers_list = _clean_batch_tickers(tickers.split(","))

    async def news_stream():
        gw = _gateway()
        semaphore = asyncio.Semaphore(8)
        by_key = {}
        errors = {}

        async def fetch_one(ticker):
            async with semaphore:
                try:
                    result = await asyncio.to_thread(gw.get_news, ticker, lookback_days=lookback_days)
                    return ticker, result
                except Exception as exc:
                    logger.warning("News search failed for %s: %s", ticker, exc)
                    return ticker, {"articles": [], "error": str(exc)}

        tasks = [asyncio.create_task(fetch_one(ticker)) for ticker in tickers_list]
        completed_count = 0
        try:
            for task in asyncio.as_completed(tasks):
                ticker, result = await task
                completed_count += 1
                if result.get("error"):
                    errors[ticker] = result["error"]
                changed = {}
                for article in result.get("articles") or []:
                    key = article.get("uuid") or article.get("link")
                    if not key:
                        continue
                    if key not in by_key:
                        by_key[key] = {**article, "tickers": [ticker]}
                        changed[key] = by_key[key]
                    elif ticker not in by_key[key]["tickers"]:
                        by_key[key]["tickers"].append(ticker)
                        changed[key] = by_key[key]
                # Updates may include an existing article with another matching ticker.
                yield json.dumps({
                    "articles": list(changed.values()), "count": len(changed),
                    "total_articles": len(by_key), "completed_tickers": completed_count,
                    "total_tickers": len(tickers_list), "completed": False, "errors": errors,
                }) + "\n"
            # Always terminate, including empty, partial and failed requests.
            yield json.dumps({
                "articles": [], "count": 0, "total_articles": len(by_key),
                "completed_tickers": completed_count, "total_tickers": len(tickers_list),
                "completed": True, "errors": errors,
            }) + "\n"
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return StreamingResponse(news_stream(), media_type="application/x-ndjson")


@event_signals_router.get(
    "/insider-transactions/{ticker}",
    summary="Insider transactions",
    response_description="Latest insider buy/sell transactions for a ticker.",
    responses=data_responses("insider_transactions"),
)
async def data_insider_transactions(
    ticker: str,
    limit: int = Query(50, ge=1, le=200, description="Maximum number of insider transactions to return"),
):
    """Get latest insider transactions for a ticker."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_insider_transactions, ticker, limit)


@fundamentals_router.get(
    "/company/{ticker}",
    summary="Company profile",
    response_description="Company profile fields as returned by the upstream vendor.",
    responses=data_responses("company"),
)
async def data_company(ticker: str):
    """Get company profile (name, sector, industry, exchange, country, website)."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_company_info, ticker)


@fundamentals_router.get(
    "/extended-info/{ticker}",
    summary="Extended metrics",
    response_description="Extended metrics: beta, market cap, margins, PE, and more.",
    responses=data_responses("extended_info"),
)
async def data_extended(ticker: str):
    """Get extended metrics (beta, market cap, margins, PE, etc.)."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_extended_info, ticker)


@fundamentals_router.get(
    "/fund-info/{ticker}",
    summary="Fund/ETF info",
    response_description="ETF/fund data: AUM, expense ratio, category, holdings, sector weightings.",
    responses=data_responses("fund_info"),
)
async def data_fund_info(ticker: str):
    """Get ETF/fund-specific data (AUM, expense ratio, category, holdings, sector weightings)."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_fund_info, ticker)


@fundamentals_router.get(
    "/fundamentals/{ticker}",
    summary="Fundamentals",
    response_description="Fundamental data for a ticker.",
    responses=data_responses("fundamentals"),
)
async def data_fundamentals(ticker: str):
    """Get fundamental data for a ticker."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_fundamentals, ticker)


# Fixed values so FastAPI answers 422 (T-318): "income" used to return 200 with no
# statements, which agents read as "this company has no financial statements".
StatementType = Literal["all", "balance_sheet", "cashflow", "income_statement"]
StatementFreq = Literal["annual", "quarterly", "both"]
ChartFreq = Literal["annual", "quarterly"]


@fundamentals_router.get(
    "/financial-statements/{ticker}",
    summary="Financial statements",
    response_description="Balance sheet, cashflow, and/or income statement.",
    responses=data_responses("financial_statements"),
)
async def data_financial_statements(
    ticker: str,
    statement_type: StatementType = Query("all", description="Which statement(s) to return."),
    freq: StatementFreq = Query(
        "quarterly",
        description=(
            "`annual` returns only `annualReports`, `quarterly` only `quarterlyReports`, "
            "`both` returns both lists."
        ),
    ),
):
    """Get balance sheet, cashflow, and/or income statement.

    `freq` picks which report list comes back: `annual`, `quarterly`, or `both`.
    """
    await _ensure_ticker_exists(ticker)
    gw = _gateway()
    return await _fundamentals_or_503(
        gw.get_financial_statements, ticker, statement_type=statement_type, freq=freq
    )


@fundamentals_router.get(
    "/financial-charts/{ticker}",
    summary="Financial charts",
    response_description="Chart-ready time series for fundamentals (Revenue, EPS, Debt, FCF, etc.).",
    responses=data_responses("financial_charts"),
)
async def data_financial_charts(
    ticker: str,
    freq: ChartFreq = Query("annual", description="Annual or quarterly periods."),
):
    """Get chart-ready time series for fundamentals (Revenue, EPS, Debt, FCF, etc.)."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_financial_charts, ticker, freq)


# yfinance (0.2.63) turns an unknown period or interval into an empty table, which came back
# as a cached 200 with count 0, so an agent sending "6m" or "1day" was told the stock had no
# price history (T-507). Checked here, before any vendor call.
HISTORICAL_PERIODS = ("1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max")
HISTORICAL_INTERVALS = (
    "1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h", "1d", "5d", "1wk", "1mo", "3mo",
)


def _bad_choice_detail(name: str, value: str, allowed: tuple) -> str:
    return f"{name} '{value}' is not supported; use one of: {', '.join(allowed)}"


HISTORICAL_BAD_PERIOD_EXAMPLE = _bad_choice_detail("period", "6m", HISTORICAL_PERIODS)
HISTORICAL_BAD_INTERVAL_EXAMPLE = _bad_choice_detail("interval", "1day", HISTORICAL_INTERVALS)


@market_data_router.get(
    "/historical/{ticker}",
    summary="Historical OHLCV",
    response_description="Historical OHLCV price data.",
    responses=data_responses(
        "historical",
        extra={
            422: {
                "content": {
                    "application/json": {
                        "examples": {
                            "bad_period": {
                                "summary": "Unknown period",
                                "value": {"detail": HISTORICAL_BAD_PERIOD_EXAMPLE},
                            },
                            "bad_interval": {
                                "summary": "Unknown interval",
                                "value": {"detail": HISTORICAL_BAD_INTERVAL_EXAMPLE},
                            },
                        }
                    }
                }
            }
        },
    ),
)
async def data_historical(
    ticker: str,
    period: str = Query("6mo", description=", ".join(HISTORICAL_PERIODS)),
    interval: str = Query("1d", description=", ".join(HISTORICAL_INTERVALS)),
):
    """Get historical OHLCV price data.

    Answers 422 when period or interval is not one of the allowed values (the detail lists them).
    """
    if period not in HISTORICAL_PERIODS:
        raise HTTPException(status_code=422, detail=_bad_choice_detail("period", period, HISTORICAL_PERIODS))
    if interval not in HISTORICAL_INTERVALS:
        raise HTTPException(
            status_code=422, detail=_bad_choice_detail("interval", interval, HISTORICAL_INTERVALS)
        )
    await _ensure_ticker_exists(ticker)
    # Yahoo failing mid-history raises (T-274); before, charts got a 200 with count 0.
    return await _fundamentals_or_503(_gateway().get_historical, ticker, period, interval)


def _bad_date_detail(**dates: str) -> Optional[str]:
    bad = [name for name, value in dates.items() if not is_strict_iso_date(value)]
    if not bad:
        return None
    return f"{' and '.join(bad)} must be YYYY-MM-DD"


TICKER_DATA_BAD_DATE_EXAMPLE = "start_date must be YYYY-MM-DD"
TICKER_DATA_REVERSED_DATES_EXAMPLE = "start_date must be on or before end_date (got 2026-08-31 > 2026-08-01)"
INDICATORS_BAD_INDICATOR_EXAMPLE = (
    f"indicator 'sma' is not supported; use one of: {', '.join(SUPPORTED_INDICATORS)}"
)


@market_data_router.get(
    "/ticker-data/{ticker}",
    summary="OHLCV as text",
    response_description="OHLCV time series as a CSV-like string, for agents.",
    responses=data_responses(
        "ticker_data",
        extra={
            422: {
                "content": {
                    "application/json": {
                        "examples": {
                            "bad_date": {
                                "summary": "Malformed date",
                                "value": {"detail": TICKER_DATA_BAD_DATE_EXAMPLE},
                            },
                            "reversed_dates": {
                                "summary": "start_date after end_date",
                                "value": {"detail": TICKER_DATA_REVERSED_DATES_EXAMPLE},
                            },
                        }
                    }
                }
            }
        },
    ),
)
async def data_ticker_data(
    ticker: str,
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
):
    """Get OHLCV time series as text (for agents). Returns CSV-like string.

    Answers 422 when start_date or end_date is not `YYYY-MM-DD`, or when start_date is
    after end_date (equal dates are allowed).
    """
    # A malformed date failed in the vendor's strptime and came back as a bare 500, which
    # the agents read as a provider outage (T-392).
    bad = _bad_date_detail(start_date=start_date, end_date=end_date)
    if bad:
        raise HTTPException(status_code=422, detail=bad)
    # Reversed dates reached yfinance, whose YFPricesMissingError ("start date cannot be
    # after end date") _history_or_empty reports as a provider outage, so callers got a
    # retryable 503 that no retry could fix (T-398). Strict YYYY-MM-DD strings sort as dates.
    if start_date > end_date:
        raise HTTPException(
            status_code=422,
            detail=f"start_date must be on or before end_date (got {start_date} > {end_date})",
        )
    await _ensure_ticker_exists(ticker)
    # Yahoo failing mid-history raises (T-272); before, it came back as "No data found"
    # with a 200 and agents read the outage as "this stock has no price history".
    data = await _fundamentals_or_503(_gateway().get_ticker_data, ticker, start_date, end_date)
    return {"ticker": ticker.upper(), "start_date": start_date, "end_date": end_date, "data": data}


@market_data_router.get(
    "/indicators/{ticker}",
    summary="Technical indicators",
    response_description="Technical indicator values (RSI, MACD, Bollinger Bands, etc.), for agents.",
    responses=data_responses(
        "indicators",
        extra={422: {"content": {"application/json": {"example": {"detail": INDICATORS_BAD_INDICATOR_EXAMPLE}}}}},
    ),
)
async def data_indicators(
    ticker: str,
    indicator: str = Query(..., description="Indicator name (rsi, macd, macdh, etc.)"),
    curr_date: str = Query(..., description="Current date YYYY-MM-DD"),
    look_back_days: int = Query(30, ge=1, le=365, description="Days to look back"),
):
    """Get technical indicators (RSI, MACD, Bollinger Bands, etc.) for agents.

    Answers 422 when curr_date is not `YYYY-MM-DD` or the indicator is not one of the
    supported names (the detail lists them).
    """
    # Both used to fail inside the vendor as a ValueError -> bare 500, which the agents
    # read as "market data provider is unavailable" (T-392).
    bad = _bad_date_detail(curr_date=curr_date)
    if bad:
        raise HTTPException(status_code=422, detail=bad)
    if indicator not in SUPPORTED_INDICATORS:
        raise HTTPException(
            status_code=422,
            detail=f"indicator '{indicator}' is not supported; use one of: {', '.join(SUPPORTED_INDICATORS)}",
        )
    await _ensure_ticker_exists(ticker)
    # No prices loadable (Yahoo down, no cached history) raises since T-281; before, it came
    # back as a 200 table of blank values that the market analyst read as real indicators.
    data = await _fundamentals_or_503(
        _gateway().get_indicators,
        ticker.upper(),
        indicator,
        curr_date,
        look_back_days,
    )
    return {"ticker": ticker.upper(), "indicator": indicator, "data": data}


GLOBAL_NEWS_BAD_DATE_DETAIL = "curr_date must be YYYY-MM-DD"


@news_router.get(
    "/global-news",
    summary="Global/macro news",
    response_description="Global/macro news for agents.",
    responses=data_responses(
        "global_news",
        ticker_404=False,
        extra={422: {"content": {"application/json": {"example": {"detail": GLOBAL_NEWS_BAD_DATE_DETAIL}}}}},
    ),
)
async def data_global_news(
    curr_date: str = Query(..., description="Current date YYYY-MM-DD"),
    lookback_days: int = Query(7, ge=1, le=90, description="Days to look back"),
    limit: int = Query(10, ge=1, le=50, description="Max articles to return"),
    query: Optional[str] = Query(None, description="Optional search focus"),
):
    """Get global/macro news for agents."""
    # A malformed date used to reach every news source, each failed parsing it, and the
    # route answered a bare 500 (T-308).
    if not is_strict_iso_date(curr_date):
        raise HTTPException(status_code=422, detail=GLOBAL_NEWS_BAD_DATE_DETAIL)
    try:
        data = await asyncio.to_thread(
            _gateway().get_global_news,
            curr_date,
            lookback_days,
            limit,
            query,
        )
    except NewsProviderUnavailable:
        # Every news source failed: retryable, not "no news" and not a server bug (T-308).
        raise global_news_unavailable_error()
    return {"data": data}


INSIDER_SENTIMENT_UNAVAILABLE = "Insider sentiment is not available (no data source configured)"


@event_signals_router.get(
    "/insider-sentiment/{ticker}",
    summary="Insider sentiment (unavailable)",
    response_description="Always 503: no insider-sentiment data source is configured.",
    responses=data_responses(
        "insider_sentiment",
        ticker_404=False,
        extra={503: {"content": {"application/json": {"example": {"detail": INSIDER_SENTIMENT_UNAVAILABLE}}}}},
    ),
)
async def data_insider_sentiment(
    ticker: str,
    curr_date: str = Query(..., description="Current date YYYY-MM-DD"),
):
    """Insider sentiment is not available: no data source is configured, so this always returns 503.

    Use `/insider-transactions/{ticker}` for raw insider buys and sells instead.
    """
    # The vendor map has no source for get_insider_sentiment (the Finnhub source the
    # docs once promised was never written), so routing would only fail with a 500.
    # Refuse up front with an honest 503 rather than invent a sentiment score.
    raise HTTPException(status_code=503, detail=INSIDER_SENTIMENT_UNAVAILABLE)


REDDIT_BAD_DATE_DETAIL = "start_date and end_date must be YYYY-MM-DD"
REDDIT_UNAVAILABLE_DETAIL = "Reddit is temporarily unavailable, try again shortly"


@news_router.get(
    "/reddit-company-social/{ticker}",
    summary="Reddit company social feed",
    response_description="Reddit discussion feed from finance subreddits for a ticker.",
    responses=data_responses(
        "reddit_company_social",
        extra={
            422: {"content": {"application/json": {"example": {"detail": REDDIT_BAD_DATE_DETAIL}}}},
            503: {
                "content": {
                    "application/json": {
                        "examples": {
                            "reddit_down": {
                                "summary": "Reddit unavailable (no API keys, or every subreddit failed)",
                                "value": {"detail": REDDIT_UNAVAILABLE_DETAIL},
                            },
                            "provider_down": {
                                "summary": "Market data provider unavailable (ticker check)",
                                "value": ERR_503_PROVIDER,
                            },
                        }
                    }
                }
            },
        },
    ),
)
async def data_reddit_company_social(
    ticker: str,
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
    search_terms: str = Query(..., description="Comma-separated terms to match (e.g. Apple,AAPL). Agent provides from get_quote/get_news."),
):
    """Get Reddit company social/discussion feed from finance subreddits. search_terms required (agent-provided).

    Answers 422 for a date that is not `YYYY-MM-DD`, and 503 with `Retry-After` when Reddit
    cannot be read (no API keys, or every subreddit failed). Subreddits that answered with
    no matching posts give a 200 with an empty `data`.
    """
    # A malformed date used to fail inside the vendor and come back as a bare 500 (T-365).
    if not (is_strict_iso_date(start_date) and is_strict_iso_date(end_date)):
        raise HTTPException(status_code=422, detail=REDDIT_BAD_DATE_DETAIL)
    await _ensure_ticker_exists(ticker)
    terms = [t.strip() for t in search_terms.split(",") if t.strip()]
    if not terms:
        raise HTTPException(400, "search_terms must contain at least one non-empty term")
    try:
        data = await asyncio.to_thread(
            _gateway().get_reddit_company_social,
            ticker.upper(),
            start_date,
            end_date,
            terms,
        )
    except RedditUnavailable:
        # Not "no chatter": the analysts read an empty feed as quiet retail discussion (T-365).
        raise upstream_unavailable_error(REDDIT_UNAVAILABLE_DETAIL)
    return {"ticker": ticker.upper(), "data": data}


@fundamentals_router.get(
    "/analyst-recommendations/{ticker}",
    summary="Analyst recommendations",
    response_description="Analyst recommendations from YahooQuery.",
    responses=data_responses("analyst_recommendations"),
)
async def data_analyst_recommendations(ticker: str):
    """Get analyst recommendations from YahooQuery."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_analyst_recommendations, ticker)


@event_signals_router.get(
    "/events/{ticker}",
    summary="Deterministic event signals",
    response_description="Deterministic technical and fundamental events for a ticker, with a comparable event score.",
    responses=data_responses(
        "events",
        extra={
            # Replaces the single captured 200 so the docs show both outcomes side by side.
            200: {
                "content": {
                    "application/json": {
                        "examples": {
                            "available": {
                                "summary": "Price history loaded",
                                "value": _EVENTS_EXAMPLES["events"],
                            },
                            "unavailable": {
                                "summary": "Price history could not be loaded (no score)",
                                "value": {
                                    "ticker": "AAPL",
                                    "events": [],
                                    "event_score": None,
                                    "dominant_events": [],
                                    "event_count": 0,
                                    "available": False,
                                    "error": "Price history could not be loaded: TimeoutError: ...",
                                    "earnings_data_unavailable": False,
                                    "warnings": [],
                                },
                            },
                        }
                    }
                }
            }
        },
    ),
)
async def data_deterministic_events(
    ticker: str,
    lookback_days: int = Query(10, ge=1, le=365, description="Trailing days for price/technical event detection."),
):
    """Get deterministic technical and fundamental events for a ticker."""
    await _ensure_ticker_exists(ticker)
    try:
        from datetime import datetime, timezone

        from backend.processing import get_ticker_event_summary

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        result = await asyncio.to_thread(
            get_ticker_event_summary,
            _gateway(),
            ticker,
            as_of_date=today,
            price_technical_lookback_days=lookback_days,
        )
        return result.model_dump()
    except Exception as e:
        # Built by the service's own helper so this reply has every key SKILL.md promises
        # (a hand-written dict here once left out `warnings`, and `resp["warnings"]` raised
        # KeyError). No score rather than 0.0, which callers would read as a quiet ticker.
        # `earnings_data_unavailable` stays false, as in the service's own unavailable reply:
        # the flag means "score computed, but earnings dates may be missing from it", and
        # here there is no score at all; `available: false` already says nothing is known.
        from ai_engine.processing.service import _unavailable_summary

        return _unavailable_summary(ticker.upper(), str(e)).model_dump()

@event_signals_router.get(
    "/future-events/{ticker}",
    summary="Upcoming earnings and ex-dividend dates",
    response_description="Upcoming earnings and ex-dividend dates (Yahoo Finance).",
    responses=data_responses(
        "future_events",
        extra={
            # Replaces the single captured 200 so the docs show both outcomes side by side.
            200: {
                "content": {
                    "application/json": {
                        "examples": {
                            "available": {
                                "summary": "Upcoming events loaded",
                                "value": _EVENTS_EXAMPLES["future_events"],
                            },
                            "unavailable": {
                                "summary": "Yahoo failed (events and count are null, not empty)",
                                "value": {
                                    "ticker": "AAPL",
                                    "events": None,
                                    "count": None,
                                    "available": False,
                                    "error": "Upcoming events unavailable: TimeoutError: ...",
                                },
                            },
                        }
                    }
                }
            }
        },
    ),
)
async def data_future_events(ticker: str):
    """Get upcoming earnings and ex-dividend dates (Yahoo Finance)."""
    await _ensure_ticker_exists(ticker)
    try:
        result = await asyncio.to_thread(_gateway().get_future_events, ticker)
    except Exception as e:
        # events is null, not [], so a Yahoo failure can't be read as "nothing coming up".
        return future_events_unavailable(ticker.upper(), e)
    # Any gateway (not just MarketDataLayer) must give clients the documented
    # available: true, without turning an unavailable marker into a success.
    if isinstance(result, dict) and result.get("available") is not False:
        result = {**result, "available": True}
    return result

@fundamentals_router.get(
    "/similar-tickers/{ticker}",
    summary="Similar tickers",
    response_description="Similar tickers based on sector/industry matching.",
    responses=data_responses("similar_tickers"),
)
async def data_similar_tickers(
    ticker: str,
    limit: int = Query(10, ge=1, le=50, description="Maximum number of similar tickers to return"),
    offset: int = Query(0, ge=0, description="Result offset for pagination"),
):
    """Get similar tickers based on sector/industry matching."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_similar_tickers, ticker, limit, offset)

@fundamentals_router.get(
    "/company-officers/{ticker}",
    summary="Company officers",
    response_description="Company officers/management team from Yahoo Finance.",
    responses=data_responses("company_officers"),
)
async def data_company_officers(ticker: str):
    """Get company officers/management team from Yahoo Finance."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_gateway().get_company_officers, ticker)




@sec_filings_router.get(
    "/edgar-filings/{ticker}",
    summary="SEC EDGAR filings",
    response_description="Recent SEC EDGAR filings: 10-K/10-Q for US issuers, 20-F/6-K/40-F for foreign private issuers.",
    responses=data_responses("edgar_filings", extra=EDGAR_503_RESPONSES),
)
async def data_edgar_filings(ticker: str):
    """Get recent SEC EDGAR filings for a ticker: 10-K/10-Q for US issuers, 20-F/6-K/40-F for foreign private issuers. Returns empty filings if not in EDGAR; 503 if SEC EDGAR is unreachable."""
    await _ensure_ticker_exists(ticker)
    return _edgar_or_503(await asyncio.to_thread(_gateway().get_edgar_filings, ticker))


@sec_filings_router.get(
    "/edgar-filing-content/{ticker}",
    summary="SEC EDGAR filing content",
    response_description="LLM-extracted filing sections (default), or full filing text when raw=true.",
    responses=data_responses("edgar_filing_content", extra=EDGAR_503_RESPONSES),
)
async def data_edgar_filing_content(
    ticker: str,
    form: Optional[str] = Query(None, description="10-K, 10-Q, 20-F, 6-K or 40-F"),
    limit: int = Query(1, ge=1, le=5, description="Max number of filings"),
    raw: bool = Query(False, description="If true, return raw text for exploration instead of LLM-extracted sections"),
    accession: Optional[str] = Query(None, description="Accession number to select one specific filing (form/limit ignored)"),
):
    """
    Get SEC EDGAR filing content.

    Args:
        ticker: Stock ticker symbol
        form: Optional form type filter (10-K, 10-Q, 20-F, 6-K or 40-F)
        limit: Number of filings to return (default 1)
        raw: If true, return full filing text for agent exploration.
             If false, return LLM-extracted sections (current behavior, default).
        accession: Optional accession number to select one specific filing.

    Returns:
        - raw=false: Extracted sections (risk_factors, mda, competition, etc.) via LLM
        - raw=true: Full filing text (sec2md markdown) for rendering / agent exploration
    """
    await _ensure_ticker_exists(ticker)
    return _edgar_or_503(
        await asyncio.to_thread(
            _gateway().get_edgar_filing_content, ticker, form, limit, raw, accession
        )
    )


# --- Report access for AI agents (portfolio deep research, etc.) ---
# These routes read our own database only and never ask Yahoo whether the ticker
# exists: with a live-quote check, one delisted or mistyped symbol in a portfolio
# turned the whole /reports/batch into a 404, and a Yahoo blip turned every saved
# report into a 503 (T-317). A ticker with no saved run gets the empty entry.


# Any signed-in user may call the reports routes, but the stored reports hold
# raw tool outputs and provider errors naming internal hosts, full prompts and
# cost. Non-admins get the cut the public ticker routes give them (T-141);
# only a real admin (is_admin is True, not just truthy) sees them as stored.
def _reports_for_viewer(reports: Any, user: object) -> Any:
    if getattr(user, "is_admin", False) is True:
        return reports
    return public_reports(reports)


@reports_router.get(
    "/reports/{ticker}",
    summary="Reports for a ticker",
    response_description="Latest (or a specific date's) analysis reports for a ticker.",
    responses=data_responses(
        "reports",
        ticker_404=False,
        auth=True,
        extra={
            400: {"content": {"application/json": {"example": ERR_400_REPORT_DATE}}},
            404: {"content": {"application/json": {"example": ERR_404_REPORT_RUN}}},
        },
    ),
)
async def data_reports_ticker(
    ticker: str,
    date: Optional[str] = Query(
        None,
        description="Optional. YYYY-MM-DD or analysis_run_id to fetch a specific run. Omit for latest.",
    ),
    current_user=Depends(get_current_user),
):
    """Get reports for one ticker. Requires authentication. Use ?date= to fetch a specific run (YYYY-MM-DD or run_id). Omit for latest."""
    gw = _gateway()
    t = ticker.upper()
    ar_id: Optional[int] = None
    date_display: str = ""
    unfinished = False
    if date and date.strip():
        wanted = date.strip()
        # str.isdigit() also accepts digits like "²", which int() then rejects
        # with a 500, so only plain ASCII digits count as a run id.
        if not (wanted.isascii() and wanted.isdigit()) and not is_strict_iso_date(wanted):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid date '{wanted}'. Use YYYY-MM-DD or a numeric analysis_run_id.",
            )
        resolved = await asyncio.to_thread(gw.get_analysis_run_for_date, t, wanted)
        # A failed, cancelled or running run (half-written, no decision, maybe
        # refunded) opens for admins only; everyone else gets the 404 below.
        if not resolved and viewer_is_admin(current_user):
            resolved = await asyncio.to_thread(
                gw.get_analysis_run_for_date, t, wanted, include_unfinished=True
            )
            unfinished = resolved is not None
        if not resolved:
            # Falling back to the latest run here used to hand back a different
            # run with 200, which callers could not tell apart from a real match.
            raise HTTPException(
                status_code=404,
                detail=f"No report found for {t} matching '{wanted}'. "
                f"See /api/data/reports/{t}/dates for available runs.",
            )
        ar_id, date_display = resolved
    else:
        latest = await asyncio.to_thread(gw.get_latest_execution_for_ticker, t)
        if latest:
            ar_id, date_display = latest
    if ar_id is None:
        return {"report_run_id": None, "report_date": None, "reports": {}, "share_url": None}
    reports = _reports_for_viewer(
        await asyncio.to_thread(gw.get_reports_with_scores, ar_id, execution_type="ticker"),
        current_user,
    )
    # A public link to an unfinished run would show half-written sections with
    # no decision to anyone holding it; only an admin can reach one here.
    share_url = None if unfinished else get_share_url(ar_id)
    return {"report_run_id": ar_id, "report_date": date_display, "reports": reports, "share_url": share_url}


@reports_router.get(
    "/reports/{ticker}/dates",
    summary="Available report dates",
    response_description="Available report dates for a ticker, newest first.",
    responses=data_responses("reports_dates", ticker_404=False, auth=True),
)
async def data_reports_ticker_dates(
    ticker: str,
    _current_user=Depends(get_current_user),
):
    """List available report dates for a ticker (newest first). Requires authentication."""
    dates = await asyncio.to_thread(_gateway().list_report_dates, ticker.upper())
    return {"ticker": ticker.upper(), "dates": dates}


@reports_router.post(
    "/reports/batch",
    summary="Reports for multiple tickers",
    response_description="Latest reports for each requested ticker, keyed by ticker.",
    responses=data_responses("reports_batch", ticker_404=False, auth=True, extra=BATCH_TICKER_RESPONSES),
)
async def data_reports_batch(
    body: ReportsBatchBody,
    current_user=Depends(get_current_user),
):
    """Get latest reports for multiple tickers. Requires authentication. Body: { \"tickers\": [\"AAPL\", \"MSFT\", ...] }. Returns tickers -> { report_date, reports }."""
    tickers = _clean_batch_tickers(body.tickers or [])
    gw = _gateway()
    result = {}
    for t in tickers:
        latest = await asyncio.to_thread(gw.get_latest_execution_for_ticker, t)
        if not latest:
            result[t] = {"report_run_id": None, "report_date": None, "reports": {}, "share_url": None}
        else:
            ar_id, date_display = latest
            reports = _reports_for_viewer(
                await asyncio.to_thread(gw.get_reports_with_scores, ar_id, execution_type="ticker"),
                current_user,
            )
            share_url = get_share_url(ar_id)
            result[t] = {"report_run_id": ar_id, "report_date": date_display, "reports": reports, "share_url": share_url}
    return {"tickers": result}


router = APIRouter()
router.include_router(market_data_router)
router.include_router(fundamentals_router)
router.include_router(news_router)
router.include_router(event_signals_router)
router.include_router(sec_filings_router)
router.include_router(reports_router)
