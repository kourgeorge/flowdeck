"""Data API, SEC Filings section: EDGAR filing lists and filing content."""

import asyncio
from typing import Optional

from fastapi import APIRouter, Query

import routers.data_api as _api
from api_docs import EDGAR_503_RESPONSES, data_responses
from routers.data_api._shared import _edgar_or_503, _ensure_ticker_exists

sec_filings_router = APIRouter(prefix="/api/data", tags=["SEC Filings"])


@sec_filings_router.get(
    "/edgar-filings/{ticker}",
    summary="SEC EDGAR filings",
    response_description="Recent SEC EDGAR filings: 10-K/10-Q for US issuers, 20-F/6-K/40-F for foreign private issuers.",
    responses=data_responses("edgar_filings", extra=EDGAR_503_RESPONSES),
)
async def data_edgar_filings(ticker: str):
    """Get recent SEC EDGAR filings for a ticker: 10-K/10-Q for US issuers, 20-F/6-K/40-F for foreign private issuers. Returns empty filings if not in EDGAR; 503 if SEC EDGAR is unreachable."""
    await _ensure_ticker_exists(ticker)
    return _edgar_or_503(await asyncio.to_thread(_api._gateway().get_edgar_filings, ticker))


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
            _api._gateway().get_edgar_filing_content, ticker, form, limit, raw, accession
        )
    )
