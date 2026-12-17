"""Data API, News section: ticker news, batch news (plain and streamed), global news, Reddit."""

import asyncio
import json
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

import routers.data_api as _api
from api_docs import (
    BATCH_TICKER_RESPONSES,
    ERR_503_PROVIDER,
    data_responses,
    global_news_unavailable_error,
    upstream_unavailable_error,
)
from data_layer.vendors.interface import NewsProviderUnavailable
from data_layer.vendors.reddit_utils import RedditUnavailable
from routers._dates import is_strict_iso_date
from routers.data_api._shared import _clean_batch_tickers, _ensure_ticker_exists, logger

news_router = APIRouter(prefix="/api/data", tags=["News"])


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
    gw = _api._gateway()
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
    gw = _api._gateway()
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
        gw = _api._gateway()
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
            _api._gateway().get_global_news,
            curr_date,
            lookback_days,
            limit,
            query,
        )
    except NewsProviderUnavailable:
        # Every news source failed: retryable, not "no news" and not a server bug (T-308).
        raise global_news_unavailable_error()
    return {"data": data}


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
            _api._gateway().get_reddit_company_social,
            ticker.upper(),
            start_date,
            end_date,
            terms,
        )
    except RedditUnavailable:
        # Not "no chatter": the analysts read an empty feed as quiet retail discussion (T-365).
        raise upstream_unavailable_error(REDDIT_UNAVAILABLE_DETAIL)
    return {"ticker": ticker.upper(), "data": data}
