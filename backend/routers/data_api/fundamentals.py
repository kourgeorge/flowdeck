"""Data API, Fundamentals section: company profile, financials, analysts, peers, officers."""

from typing import Literal

from fastapi import APIRouter, Query

import routers.data_api as _api
from api_docs import data_responses
from routers.data_api._shared import _ensure_ticker_exists, _fundamentals_or_503

fundamentals_router = APIRouter(prefix="/api/data", tags=["Fundamentals"])


@fundamentals_router.get(
    "/company/{ticker}",
    summary="Company profile",
    response_description="Company profile fields as returned by the upstream vendor.",
    responses=data_responses("company"),
)
async def data_company(ticker: str):
    """Get company profile (name, sector, industry, exchange, country, website)."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_api._gateway().get_company_info, ticker)


@fundamentals_router.get(
    "/extended-info/{ticker}",
    summary="Extended metrics",
    response_description="Extended metrics: beta, market cap, margins, PE, and more.",
    responses=data_responses("extended_info"),
)
async def data_extended(ticker: str):
    """Get extended metrics (beta, market cap, margins, PE, etc.)."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_api._gateway().get_extended_info, ticker)


@fundamentals_router.get(
    "/fund-info/{ticker}",
    summary="Fund/ETF info",
    response_description="ETF/fund data: AUM, expense ratio, category, holdings, sector weightings.",
    responses=data_responses("fund_info"),
)
async def data_fund_info(ticker: str):
    """Get ETF/fund-specific data (AUM, expense ratio, category, holdings, sector weightings)."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_api._gateway().get_fund_info, ticker)


@fundamentals_router.get(
    "/fundamentals/{ticker}",
    summary="Fundamentals",
    response_description="Fundamental data for a ticker.",
    responses=data_responses("fundamentals"),
)
async def data_fundamentals(ticker: str):
    """Get fundamental data for a ticker."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_api._gateway().get_fundamentals, ticker)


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
    gw = _api._gateway()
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
    return await _fundamentals_or_503(_api._gateway().get_financial_charts, ticker, freq)


@fundamentals_router.get(
    "/analyst-recommendations/{ticker}",
    summary="Analyst recommendations",
    response_description="Analyst recommendations from YahooQuery.",
    responses=data_responses("analyst_recommendations"),
)
async def data_analyst_recommendations(ticker: str):
    """Get analyst recommendations from YahooQuery."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_api._gateway().get_analyst_recommendations, ticker)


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
    return await _fundamentals_or_503(_api._gateway().get_similar_tickers, ticker, limit, offset)

@fundamentals_router.get(
    "/company-officers/{ticker}",
    summary="Company officers",
    response_description="Company officers/management team from Yahoo Finance.",
    responses=data_responses("company_officers"),
)
async def data_company_officers(ticker: str):
    """Get company officers/management team from Yahoo Finance."""
    await _ensure_ticker_exists(ticker)
    return await _fundamentals_or_503(_api._gateway().get_company_officers, ticker)
