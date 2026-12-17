"""Helpers shared by the Data API section modules.

Every gateway lookup goes through the package (`_api._gateway()`, which reads
`_api.get_data_gateway`) at call time rather than a name bound at import, so a
test that patches `routers.data_api._gateway` or `routers.data_api.get_data_gateway`
reaches every section the way it did when this was one module.
"""

import asyncio
import logging
from typing import Any, Dict, List

from fastapi import HTTPException

import routers.data_api as _api
from api_docs import (
    BATCH_TICKER_MAX,
    edgar_unavailable_error,
    is_valid_ticker,
    quote_provider_unavailable_error,
)
from data_layer.vendors.quote import QuoteProviderUnavailable

# One name for the whole package, as before the split, so log filters keep working.
logger = logging.getLogger("routers.data_api")


def _gateway():
    return _api.get_data_gateway()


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
        return await asyncio.to_thread(_api._gateway().get_quote, ticker)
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
