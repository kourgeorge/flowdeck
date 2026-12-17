"""Data API, Event Signals section: insider activity, deterministic events, upcoming events."""

import asyncio

from fastapi import APIRouter, HTTPException, Query

import routers.data_api as _api
from ai_engine.processing.event import future_events_unavailable
from api_docs import data_responses
from api_docs_examples import EXAMPLES as _EVENTS_EXAMPLES
from routers.data_api._shared import _ensure_ticker_exists, _fundamentals_or_503

event_signals_router = APIRouter(prefix="/api/data", tags=["Event Signals"])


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
    return await _fundamentals_or_503(_api._gateway().get_insider_transactions, ticker, limit)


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
            _api._gateway(),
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
        result = await asyncio.to_thread(_api._gateway().get_future_events, ticker)
    except Exception as e:
        # events is null, not [], so a Yahoo failure can't be read as "nothing coming up".
        return future_events_unavailable(ticker.upper(), e)
    # Any gateway (not just MarketDataLayer) must give clients the documented
    # available: true, without turning an unavailable marker into a success.
    if isinstance(result, dict) and result.get("available") is not False:
        result = {**result, "available": True}
    return result
