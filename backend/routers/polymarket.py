"""
Polymarket API Router

REST API endpoints for accessing Polymarket prediction market data.
"""

import asyncio
import logging
from typing import Dict, Any, Literal, Optional
from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel, Field

from api_docs import is_valid_ticker
from auth import get_current_user_optional
from data_layer import get_data_gateway
from models.db_models import User
from services.polymarket_service import (
    POLYMARKET_TICKER_ERROR_DETAIL,
    get_polymarket_service,
)
# The service raises the class from the backend.-prefixed module path, so catch that one.
from backend.data_layer.vendors.polymarket_vendor import PolymarketUnavailableError

logger = logging.getLogger(__name__)


async def _fetch_company_info(ticker: str) -> Optional[dict]:
    """
    Fetch company profile (name, sector, industry, country, exchange, summary,
    and current officers) for LLM keyword generation.  Runs the blocking
    gateway calls off the event loop and never raises — returns None on failure
    so the endpoint degrades gracefully.
    """
    try:
        from data_layer.vendors.y_finance import get_company_officers
        info, officers_data = await asyncio.gather(
            asyncio.to_thread(get_data_gateway().get_company_info, ticker),
            asyncio.to_thread(get_company_officers, ticker),
            return_exceptions=True,
        )
        if isinstance(info, Exception):
            logger.warning(f"Could not fetch company info for {ticker}: {info}")
            return None
        info_dict: Dict[str, Any] = info  # type: ignore[assignment]
        # Merge current officers list (names + titles) into company_info so the
        # LLM keyword generator uses real, up-to-date management rather than
        # relying on its training-data knowledge of former executives.
        if isinstance(officers_data, Exception):
            # During a Yahoo outage the officers call raises (T-279); keywords still get
            # built from the profile, just without current executives for this request.
            logger.warning(f"Could not fetch company officers for {ticker}: {officers_data}")
        else:
            officers_dict: Dict[str, Any] = officers_data  # type: ignore[assignment]
            officers = officers_dict.get("officers") or []
            info_dict["officers"] = [
                {"name": o["name"], "title": o["title"]}
                for o in officers
                if o.get("name") and o.get("title")
            ]
        return info_dict
    except Exception as e:
        logger.warning(f"Could not fetch company info for {ticker}: {e}")
        return None

router = APIRouter(prefix="/api/polymarket", tags=["Prediction Markets"])

POLYMARKET_UNAVAILABLE_DETAIL = "Polymarket data temporarily unavailable"
POLYMARKET_RETRY_AFTER_SEC = 30
# Fixed answers for unexpected errors on these anonymous routes. The raw
# exception can carry vendor URLs, LLM provider messages or keys (a scout saw
# "api_key=sk-..." reach the caller), so it goes to the log only (T-419, T-466).
# POLYMARKET_TICKER_ERROR_DETAIL lives in the service, which uses it in its 200 answer.
POLYMARKET_MARKET_NOT_FOUND_DETAIL = "Market not found"
POLYMARKET_HISTORY_NOT_FOUND_DETAIL = "Market history not found"
POLYMARKET_HEALTH_UNHEALTHY_MESSAGE = "Polymarket API is not accessible"
# Bounds on a Retry-After copied from Polymarket's own 429, so a 0 or a huge
# value from them doesn't make clients hammer us or give up for hours (T-227).
POLYMARKET_RETRY_AFTER_MIN_SEC = 1
POLYMARKET_RETRY_AFTER_MAX_SEC = 300


def _polymarket_unavailable_error(error: Optional[Exception] = None) -> HTTPException:
    # Same retryable shape as the quote 503: an empty 200 read as "no relevant
    # markets" when Polymarket was actually down (T-225).
    retry_after = getattr(error, "retry_after", None)
    if isinstance(retry_after, int):
        retry_after = min(max(retry_after, POLYMARKET_RETRY_AFTER_MIN_SEC), POLYMARKET_RETRY_AFTER_MAX_SEC)
    else:
        retry_after = POLYMARKET_RETRY_AFTER_SEC
    return HTTPException(
        status_code=503,
        detail=POLYMARKET_UNAVAILABLE_DETAIL,
        headers={"Retry-After": str(retry_after)},
    )


# Listed on the list routes so OpenAPI readers see the outage answer and don't
# mistake an empty list for "Polymarket is down" (T-226).
POLYMARKET_UNAVAILABLE_RESPONSES = {
    503: {
        "description": (
            "Polymarket could not be reached, so this is not \"no markets\"; "
            f"retry after the Retry-After header (usually {POLYMARKET_RETRY_AFTER_SEC} seconds; "
            "Polymarket's own value when it rate-limited us)."
        ),
        "content": {"application/json": {"example": {"detail": POLYMARKET_UNAVAILABLE_DETAIL}}},
    },
}


# Response models
class MarketResponse(BaseModel):
    """Single market response."""
    id: str
    question: str
    description: str
    # None means Polymarket gave no usable price / no 24h change; we don't
    # substitute 50% or 0 for those.
    probability: Optional[float] = Field(default=None, ge=0, le=1)
    change_24h: Optional[float] = None
    volume: int
    liquidity: int
    end_date: str
    category: str
    relevance_score: Optional[float] = None
    narrative: Optional[str] = None
    matched_keyword: Optional[str] = None
    url: str
    event_title: Optional[str] = None
    event_slug: Optional[str] = None
    event_description: Optional[str] = None


class NarrativeSentiment(BaseModel):
    """Sentiment for a narrative category."""
    sentiment: Optional[float] = Field(default=None, ge=0, le=1)
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    market_count: int
    trend: str


class TickerSentimentResponse(BaseModel):
    """Aggregated sentiment response for a ticker."""
    ticker: str
    overall_sentiment: Optional[float] = Field(default=None, ge=0, le=1)
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    trend: str
    narratives: dict[str, NarrativeSentiment]
    top_markets: list[MarketResponse]
    last_updated: str
    market_count: int
    search_keywords: list[str] = []
    error: Optional[str] = None
    # Set when Polymarket went down part-way through the keyword search, so
    # top_markets may be missing markets the later keywords would have found (T-235).
    partial: bool = False
    note: Optional[str] = None


@router.get(
    "/ticker/{ticker}",
    response_model=TickerSentimentResponse,
    summary="Get Polymarket sentiment for a ticker"
)
async def get_ticker_predictions(
    ticker: str,
    max_markets: int = Query(default=100, ge=10, le=100, description="Markets fetched across keyword searches"),
    top_n: int = Query(default=30, ge=1, le=30, description="Markets returned"),
    current_user: Optional[User] = Depends(get_current_user_optional)
):
    """
    Get the Polymarket prediction markets relevant to a stock ticker.
    
    This endpoint:
    1. Maps the ticker to relevant narrative categories
    2. Searches Polymarket for related markets
    3. Scores markets by relevance
    4. Returns the top markets with their probabilities and volume
    
    **No overall sentiment**: this endpoint deliberately computes no overall
    sentiment, confidence or trend. An event probability has no stock-return
    direction, so `overall_sentiment` and `confidence` are null and the trend
    is "unknown". Read each market on its own.
    
    **Example**: For NVDA, finds markets about:
    - Direct mentions (NVDA stock, Nvidia earnings)
    - Industry (AI stocks, semiconductor sector)
    - Macro factors (Fed rates, tech sector outlook)
    """
    # This route is public, and every request may cost a paid LLM call plus
    # several Polymarket searches, with the ticker pasted into the prompt. So
    # refuse anything that isn't a ticker before any lookup (T-419).
    ticker = ticker.upper()
    if not is_valid_ticker(ticker):
        raise HTTPException(status_code=422, detail="Invalid ticker symbol")

    try:
        service = get_polymarket_service()

        # Company info drives LLM keyword generation; None is tolerated (falls
        # back to deterministic keywords).
        company_info = await _fetch_company_info(ticker)

        # get_ticker_sentiment is synchronous and slow (LLM keyword call, then
        # up to 10 Polymarket searches in a row). The server runs one worker,
        # so calling it inline froze every other request while a Daily Brief
        # fetched markets for each priority ticker.
        result = await asyncio.to_thread(
            service.get_ticker_sentiment,
            ticker=ticker,
            company_info=company_info,
            max_markets=max_markets,
            top_n=top_n,
        )
        
        return result
        
    except Exception:
        # The raw error can carry vendor URLs, LLM provider messages or config
        # details, so it goes to the log only, never to the anonymous caller.
        logger.exception(f"Error fetching Polymarket data for {ticker}")
        raise HTTPException(
            status_code=500,
            detail=POLYMARKET_TICKER_ERROR_DETAIL,
        )


@router.get(
    "/markets/relevant/{ticker}",
    response_model=list[MarketResponse],
    summary="Get relevant markets for a ticker",
    responses=POLYMARKET_UNAVAILABLE_RESPONSES,
)
async def get_relevant_markets(
    ticker: str,
    limit: int = Query(default=20, ge=1, le=100),
    current_user: Optional[User] = Depends(get_current_user_optional)
):
    """
    Get list of relevant Polymarket markets for a ticker without aggregation.
    
    Returns markets ranked by relevance score, useful for displaying
    individual markets to users.
    """
    # Same guard as /ticker/: public route, and any text used to go on to
    # Yahoo and Polymarket and come back as 200 [] (T-466).
    ticker = ticker.upper()
    if not is_valid_ticker(ticker):
        raise HTTPException(status_code=422, detail="Invalid ticker symbol")

    try:
        service = get_polymarket_service()

        company_info = await _fetch_company_info(ticker)

        markets = await asyncio.to_thread(
            service.get_relevant_markets,
            ticker=ticker,
            company_info=company_info,
            limit=limit
        )
        
        return markets

    except PolymarketUnavailableError as e:
        logger.warning(f"Polymarket unavailable: {e}")
        raise _polymarket_unavailable_error(e)
    except Exception:
        logger.exception(f"Error fetching relevant markets for {ticker}")
        raise HTTPException(status_code=500, detail=POLYMARKET_TICKER_ERROR_DETAIL)


@router.get(
    "/markets/trending",
    response_model=list[MarketResponse],
    summary="Get trending prediction markets",
    responses=POLYMARKET_UNAVAILABLE_RESPONSES,
)
async def get_trending_markets(
    # A Literal so an unknown category is a 422: before T-406 any text was
    # accepted and silently answered with the same unfiltered list.
    category: Literal["finance", "crypto", "politics", "economics"] = Query(
        default="finance", description="Market category"
    ),
    limit: int = Query(default=20, ge=1, le=100),
    current_user: Optional[User] = Depends(get_current_user_optional)
):
    """
    Get the active prediction markets with the most trading volume in the
    last 24 hours, within one category.

    Categories (any other value is a 422):
    - finance: Polymarket's "finance" tag (stocks, earnings, etc.)
    - crypto: Polymarket's "crypto" tag
    - politics: Polymarket's "politics" tag
    - economics: Polymarket's "economy" tag (economic indicators, Fed, etc.)
    """
    try:
        service = get_polymarket_service()
        
        markets = await asyncio.to_thread(
            service.get_trending_markets,
            category=category,
            limit=limit
        )
        
        return markets

    except PolymarketUnavailableError as e:
        logger.warning(f"Polymarket unavailable: {e}")
        raise _polymarket_unavailable_error(e)
    except Exception:
        logger.exception("Error fetching trending markets")
        raise HTTPException(status_code=500, detail=POLYMARKET_TICKER_ERROR_DETAIL)


@router.get(
    "/health",
    summary="Check Polymarket service health"
)
async def health_check():
    """
    Check if Polymarket API is accessible and service is operational.
    
    Returns:
    - status: "healthy" or "unhealthy"
    - message: Description of status
    """
    try:
        service = get_polymarket_service()
        is_healthy = await asyncio.to_thread(service.health_check)
        
        if is_healthy:
            return {
                "status": "healthy",
                "message": "Polymarket API is accessible"
            }
        else:
            return {
                "status": "unhealthy",
                "message": POLYMARKET_HEALTH_UNHEALTHY_MESSAGE
            }
            
    except Exception:
        # This answers 200 with no login, so error text here would be
        # readable by anyone polling the health route.
        logger.exception("Polymarket health check failed")
        return {
            "status": "unhealthy",
            "message": POLYMARKET_HEALTH_UNHEALTHY_MESSAGE
        }


# Optional: Market details endpoint
@router.get(
    "/market/{market_id}",
    summary="Get detailed information about a specific market",
    responses=POLYMARKET_UNAVAILABLE_RESPONSES,
)
async def get_market_details(
    market_id: str,
    current_user: Optional[User] = Depends(get_current_user_optional)
):
    """
    Get detailed information about a specific Polymarket market.
    
    Includes:
    - Full question and description
    - Current probabilities for all outcomes
    - Trading volume and liquidity
    - Resolution criteria
    - Historical data (if available)
    """
    from backend.data_layer.vendors import polymarket_vendor
    
    try:
        market = await asyncio.to_thread(polymarket_vendor.get_market_details, market_id)
        return polymarket_vendor.format_market_for_display(market)

    except PolymarketUnavailableError as e:
        # Must come before the PolymarketAPIError branch (its parent): a 404
        # "Market not found" for an outage told clients the ID was wrong, so
        # they never retried (T-228).
        logger.warning(f"Polymarket unavailable fetching market {market_id}: {e}")
        raise _polymarket_unavailable_error(e)
    except polymarket_vendor.PolymarketAPIError as e:
        logger.warning(f"Error fetching market {market_id}: {e}")
        raise HTTPException(status_code=404, detail=POLYMARKET_MARKET_NOT_FOUND_DETAIL)
    except Exception:
        logger.exception(f"Unexpected error fetching market {market_id}")
        raise HTTPException(status_code=500, detail=POLYMARKET_TICKER_ERROR_DETAIL)


# Optional: Market history endpoint
@router.get(
    "/market/{market_id}/history",
    summary="Get historical probability data for a market",
    responses=POLYMARKET_UNAVAILABLE_RESPONSES,
)
async def get_market_history(
    market_id: str,
    days: int = Query(default=30, ge=1, le=365),
    current_user: Optional[User] = Depends(get_current_user_optional)
):
    """
    Get historical probability data for a market.
    
    Useful for:
    - Tracking how sentiment evolved over time
    - Identifying trend changes
    - Analyzing prediction accuracy
    """
    from backend.data_layer.vendors import polymarket_vendor
    from datetime import datetime, timedelta, timezone

    try:
        # UTC, as the vendor turns these into CLOB Unix-second bounds (T-411).
        now = datetime.now(timezone.utc)
        end_date = now.strftime("%Y-%m-%d")
        start_date = (now - timedelta(days=days)).strftime("%Y-%m-%d")
        
        history = await asyncio.to_thread(
            polymarket_vendor.get_market_history,
            market_id=market_id,
            start_date=start_date,
            end_date=end_date
        )
        
        return {
            "market_id": market_id,
            "start_date": start_date,
            "end_date": end_date,
            "history": history
        }

    except PolymarketUnavailableError as e:
        # Before the PolymarketAPIError branch, as in get_market_details (T-228).
        logger.warning(f"Polymarket unavailable fetching history for {market_id}: {e}")
        raise _polymarket_unavailable_error(e)
    except polymarket_vendor.PolymarketAPIError as e:
        logger.warning(f"Error fetching history for market {market_id}: {e}")
        raise HTTPException(status_code=404, detail=POLYMARKET_HISTORY_NOT_FOUND_DETAIL)
    except Exception:
        logger.exception(f"Unexpected error fetching history for {market_id}")
        raise HTTPException(status_code=500, detail=POLYMARKET_TICKER_ERROR_DETAIL)

# Made with Bob
