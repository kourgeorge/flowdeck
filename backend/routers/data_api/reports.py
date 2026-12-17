"""Data API, Reports section: saved analysis reports for one or many tickers."""

import asyncio
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

import routers.data_api as _api
from api_docs import (
    BATCH_TICKER_RESPONSES,
    ERR_400_REPORT_DATE,
    ERR_404_REPORT_RUN,
    data_responses,
)
from auth import get_current_user
from routers._dates import is_strict_iso_date
from routers._public_report import public_reports, viewer_is_admin
from routers.data_api._shared import _clean_batch_tickers

reports_router = APIRouter(prefix="/api/data", tags=["Reports"])


class ReportsBatchBody(BaseModel):
    tickers: List[str] = []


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
    gw = _api._gateway()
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
    share_url = None if unfinished else _api.get_share_url(ar_id)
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
    dates = await asyncio.to_thread(_api._gateway().list_report_dates, ticker.upper())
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
    gw = _api._gateway()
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
            share_url = _api.get_share_url(ar_id)
            result[t] = {"report_run_id": ar_id, "report_date": date_display, "reports": reports, "share_url": share_url}
    return {"tickers": result}
