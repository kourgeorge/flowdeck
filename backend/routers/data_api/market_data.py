"""Data API, Market Data section: quotes, rates, movers, overview, price history, indicators."""

import asyncio
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException, Query

import routers.data_api as _api
from api_docs import ERR_504_SECTION, data_responses
from data_layer.vendors.yfinance_quotes import SUPPORTED_INDICATORS
from routers._dates import is_strict_iso_date
from routers.data_api._shared import (
    _ensure_ticker_exists,
    _fundamentals_or_503,
    _get_quote_or_503,
    _ticker_not_found_detail,
    logger,
)

market_data_router = APIRouter(prefix="/api/data", tags=["Market Data"])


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
    return await asyncio.to_thread(_api._gateway().get_market_rates)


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
    return await _fundamentals_or_503(_api._gateway().get_daily_market_movers, count)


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
    gw = _api._gateway()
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
    gw = _api._gateway()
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
    return await _fundamentals_or_503(_api._gateway().get_historical, ticker, period, interval)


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
    data = await _fundamentals_or_503(_api._gateway().get_ticker_data, ticker, start_date, end_date)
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
        _api._gateway().get_indicators,
        ticker.upper(),
        indicator,
        curr_date,
        look_back_days,
    )
    return {"ticker": ticker.upper(), "indicator": indicator, "data": data}
