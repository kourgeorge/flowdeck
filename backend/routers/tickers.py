"""Ticker widgets, ticker page, and historical reports by run."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from auth import get_current_user_optional
from config import MAJOR_TICKERS
from database import get_db
from models.schemas import (
    ReportData,
    ReportScoreSummary,
    TickerEventDetailsResponse,
    TickerEventSummariesResponse,
    TickerEventSummaryLite,
    TickerPageData,
    TickerQuote,
    TickerWidget,
    WidgetsResponse,
    Recommendation,
    HistoricalAnalysis,
    RunComparison,
)
from ai_engine.report_meta import pick_recommendation_meta
from ai_engine.tradingagents.agents.trader.trader import tps_levels
from api_docs import (
    TICKER_LIST_MAX,
    TICKER_LIST_RESPONSES,
    TICKER_PATTERN,
    WIDGETS_BAD_DATE_DETAIL,
    WIDGETS_RESPONSES,
    is_valid_ticker,
    quote_provider_unavailable_error,
)
from data_layer import get_data_gateway
from data_layer.vendors.quote import QuoteProviderUnavailable
from services import token_service
from services.report_service import diff_run_reports
from services.share_service import get_share_url
from utils.dates import today_utc_iso
from routers._dates import is_strict_iso_date
from routers._public_report import FAILED_STEP_PREVIEW, public_resources, public_step, viewer_is_admin
from processing import (
    get_cached_ticker_event_summary,
    get_ticker_event_summary,
    warm_ticker_event_summary_async,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tickers", tags=["Ticker Pages"])

# These list routes are public; without a cap one logged-out request carrying
# thousands of symbols fanned out to thousands of Yahoo quote/profile calls and
# tied up the 4 shared event warm-up threads, getting us rate-limited for all users.
# The frontend sends subscription lists in chunks of this size.
MAX_TICKERS_PER_REQUEST = TICKER_LIST_MAX
# Shared with /api/analyses/start and subscriptions via api_docs.TICKER_PATTERN.
_TICKERS_QUERY_DESCRIPTION = (
    f"Comma-separated list of tickers (at most {TICKER_LIST_MAX} after de-duplication; "
    f"each must match {TICKER_PATTERN}, else 422)"
)


def _parse_ticker_list(tickers: str) -> list[str]:
    """Split a comma-separated tickers query into a clean, capped list.

    Strips, upper-cases, drops empties and de-duplicates (keeping order) before
    counting, so "AAPL,,aapl" counts as one. Raises 422 on a bad symbol or when
    more than MAX_TICKERS_PER_REQUEST remain, before any loader runs.
    """
    result: list[str] = []
    seen: set[str] = set()
    for raw in tickers.split(","):
        ticker = raw.strip().upper()
        if not ticker or ticker in seen:
            continue
        if not is_valid_ticker(ticker):
            # Echo at most 32 chars so a huge junk item can't bloat the error.
            raise HTTPException(status_code=422, detail=f"Invalid ticker symbol: {ticker[:32]!r}")
        seen.add(ticker)
        result.append(ticker)
        if len(result) > MAX_TICKERS_PER_REQUEST:
            raise HTTPException(
                status_code=422,
                detail=f"At most {MAX_TICKERS_PER_REQUEST} tickers per request",
            )
    return result


def _normalize_confidence(value: object) -> Optional[float]:
    """Return normalized confidence only when it is a valid 0-1 numeric value."""
    if not isinstance(value, (int, float)):
        return None
    confidence = float(value)
    if 0.0 <= confidence <= 1.0:
        return confidence
    return None


def _normalize_score_confidence(value: object) -> Optional[float]:
    """Convert a 0-5 score to normalized confidence (0-1)."""
    if not isinstance(value, (int, float)):
        return None
    score = float(value)
    if 0.0 <= score <= 5.0:
        return score / 5.0
    return None


def _extract_confidence(*metas: object) -> Optional[float]:
    """Pick first available confidence from metadata, with score/5 fallback."""
    for meta in metas:
        if not isinstance(meta, dict):
            continue
        confidence = _normalize_confidence(meta.get("confidence"))
        if confidence is not None:
            return confidence
        confidence_from_score = _normalize_score_confidence(meta.get("score"))
        if confidence_from_score is not None:
            return confidence_from_score
    return None


def _get_ticker_widgets_sync(
    tickers: Optional[str],
    date: Optional[str],
    only_date: bool = False,
    limit: Optional[int] = None,
    offset: int = 0,
    recent_days: Optional[int] = None,
    latest_analyzed: bool = False,
    include_events: bool = True,
) -> WidgetsResponse:
    """Sync implementation of widget data (runs in thread pool to avoid blocking event loop)."""
    gw = get_data_gateway()
    use_major_split = False
    major_set: set[str] = set()
    total_count: Optional[int] = None
    if tickers:
        ticker_list = _parse_ticker_list(tickers)
    else:
        # Reports are filed under the UTC date of Execution.created_at, so the
        # server's local date picked the wrong day for hours each night.
        report_date = date or today_utc_iso()
        recent_window_days = recent_days if recent_days and recent_days > 1 else None
        if latest_analyzed and limit is not None:
            ticker_list, total_count = gw.get_latest_analyzed_tickers_paginated(limit, offset)
        elif latest_analyzed:
            ticker_list = gw.get_latest_analyzed_tickers()
        elif only_date and limit is not None:
            if recent_window_days:
                ticker_list, total_count = gw.get_tickers_with_reports_for_recent_days_paginated(
                    report_date, recent_window_days, limit, offset
                )
            else:
                ticker_list, total_count = gw.get_tickers_with_reports_for_date_paginated(
                    report_date, limit, offset
                )
        else:
            if only_date:
                if recent_window_days:
                    tickers_for_date = gw.get_tickers_with_reports_for_recent_days(
                        report_date, recent_window_days
                    )
                else:
                    tickers_for_date = gw.get_tickers_with_reports_for_date(report_date)
                ticker_list = [t.upper() for t in tickers_for_date]
            else:
                major_set = {t.upper() for t in MAJOR_TICKERS}
                ticker_list = list(MAJOR_TICKERS)
                use_major_split = True

    widgets = []
    quotes_dict = {}
    try:
        quotes_dict = gw.get_quotes_batch(ticker_list)
    except Exception as e:
        print(f"Warning: Failed to fetch market quotes: {e}")

    company_names: dict[str, Optional[str]] = {}
    try:
        company_infos = gw.get_company_info_batch(ticker_list)
        company_names = {
            t: (company_infos.get(t) or {}).get("name") or None
            for t in ticker_list
        }
    except Exception:
        company_names = {t: None for t in ticker_list}

    event_summaries: dict[str, dict[str, object]] = {}
    if include_events:
        today = datetime.now().strftime("%Y-%m-%d")
        for ticker in ticker_list:
            try:
                summary = get_cached_ticker_event_summary(ticker, as_of_date=today)
                if summary is None:
                    warm_ticker_event_summary_async(gw, ticker, as_of_date=today)
                    # Cache miss: still loading, so no flag yet.
                    event_summaries[ticker] = {
                        "dominant_events": None,
                        "event_count": None,
                        "available": None,
                        "error": None,
                    }
                elif not summary.available:
                    logger.warning("Event summary unavailable for %s: %s", ticker, getattr(summary, "error", None))
                    # Price history could not be loaded (T-101), so the 0 count is not
                    # "nothing happened"; keep it unknown so cards don't show "0 tracked".
                    event_summaries[ticker] = {
                        "dominant_events": None,
                        "event_count": None,
                        "available": False,
                        # Fixed text: summary.error can name internal hosts (info-service).
                        "error": "Event data unavailable.",
                    }
                else:
                    event_summaries[ticker] = {
                        "dominant_events": summary.dominant_events[:3],
                        "event_count": summary.event_count,
                        "available": True,
                        "error": None,
                    }
            except Exception:
                # Fixed message: raw exception text must not reach the client.
                event_summaries[ticker] = {
                    "dominant_events": None,
                    "event_count": None,
                    "available": False,
                    "error": "Event data unavailable.",
                }

    latest_widget_data = {}
    try:
        latest_widget_data = gw.get_latest_widget_data_for_tickers(ticker_list)
    except Exception as e:
        print(f"Warning: Failed to get latest widget data batch: {e}")

    for ticker in ticker_list:
        quote_data = quotes_dict.get(ticker) if quotes_dict else None
        quote = None
        if quote_data and isinstance(quote_data, dict):
            try:
                quote = TickerQuote(**quote_data)
            except Exception:
                quote = None
        if quote is None:
            try:
                single_quote_data = gw.get_quote(ticker)
                if single_quote_data and isinstance(single_quote_data, dict):
                    quote = TickerQuote(**single_quote_data)
            except Exception:
                pass

        latest_date = None
        recommendation = None
        confidence = None
        report_scores = None

        try:
            latest_payload = latest_widget_data.get(ticker) or {}
            latest_date = latest_payload.get("report_date")
            scores_raw = latest_payload.get("reports_with_scores") or {}
            if scores_raw:
                report_scores = {
                    k: ReportScoreSummary(score=v.get("score"), score_label=v.get("score_label"))
                    for k, v in scores_raw.items()
                    if v.get("score") is not None or v.get("score_label")
                }
                if not report_scores:
                    report_scores = None
                _rec_key, rec_meta = pick_recommendation_meta(scores_raw)
                if rec_meta:
                    recommendation = rec_meta["recommendation"]
                    # Confidence must come from the report that made the call, not
                    # from another report that happens to carry one (T-129).
                    confidence = _extract_confidence(rec_meta)
        except Exception as e:
            print(f"Warning: Failed to get batched reports for {ticker}: {e}")

        is_major = (ticker.upper() in major_set) if use_major_split else None
        company_name = company_names.get(ticker)
        event_summary = event_summaries.get(
            ticker,
            {"dominant_events": None, "event_count": None, "available": None, "error": None},
        )
        if quote:
            widget = TickerWidget(
                ticker=ticker,
                name=company_name,
                current_price=quote.current_price,
                daily_change=quote.daily_change,
                daily_change_percent=quote.daily_change_percent,
                recommendation=recommendation if latest_date else None,
                confidence=confidence,
                report_date=latest_date,
                has_report=latest_date is not None,
                market_status=quote.market_status,
                report_scores=report_scores,
                is_major=is_major,
                currency=getattr(quote, "currency", None),
                dominant_events=event_summary["dominant_events"],
                event_count=event_summary["event_count"],
                events_available=event_summary["available"],
                events_error=event_summary["error"],
            )
        else:
            widget = TickerWidget(
                ticker=ticker,
                name=company_name,
                current_price=0.0,
                # No quote means the change is unknown, not a flat day: a 0.0 here
                # was counted by Portfolio Pulse's average move and could show up
                # as "best performer +0.00%".
                daily_change=None,
                daily_change_percent=None,
                recommendation=recommendation if latest_date else None,
                confidence=confidence,
                report_date=latest_date,
                has_report=latest_date is not None,
                market_status="UNKNOWN",
                report_scores=report_scores,
                is_major=is_major,
                dominant_events=event_summary["dominant_events"],
                event_count=event_summary["event_count"],
                events_available=event_summary["available"],
                events_error=event_summary["error"],
            )
        widgets.append(widget)

    return WidgetsResponse(widgets=widgets, total=total_count)


def _get_ticker_event_summaries_sync(tickers: str) -> TickerEventSummariesResponse:
    """Batch-load deterministic event summaries for list views."""
    gw = get_data_gateway()
    ticker_list = _parse_ticker_list(tickers)

    if not ticker_list:
        return TickerEventSummariesResponse(summaries={})

    today = datetime.now().strftime("%Y-%m-%d")
    summaries: dict[str, TickerEventSummaryLite] = {}

    def _load_one(ticker: str) -> tuple[str, TickerEventSummaryLite]:
        try:
            summary = get_ticker_event_summary(gw, ticker, as_of_date=today)
        except Exception:
            logger.warning("Event summary failed for %s", ticker, exc_info=True)
            # Keep the reason short and generic: the exception text can carry gateway internals.
            return ticker, TickerEventSummaryLite(
                dominant_events=None,
                event_count=None,
                available=False,
                error="Event summary could not be computed.",
            )
        # An unavailable summary (no price history) must stay unknown:
        # returning [] / 0 made list views show "0 tracked" for a ticker we never looked at.
        if summary is None or not summary.available:
            if summary is not None:
                logger.warning("Event summary unavailable for %s: %s", ticker, getattr(summary, "error", None))
            return ticker, TickerEventSummaryLite(
                dominant_events=None,
                event_count=None,
                available=False,
                error="Event data unavailable.",
            )
        return (
            ticker,
            TickerEventSummaryLite(
                dominant_events=summary.dominant_events[:3],
                event_count=summary.event_count,
                available=True,
            ),
        )

    max_workers = min(4, len(ticker_list))
    if max_workers <= 1:
        for ticker in ticker_list:
            key, summary = _load_one(ticker)
            summaries[key] = summary
        return TickerEventSummariesResponse(summaries=summaries)

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ticker-event-batch") as executor:
        futures = {executor.submit(_load_one, ticker): ticker for ticker in ticker_list}
        for future in as_completed(futures):
            ticker, summary = future.result()
            summaries[ticker] = summary

    ordered = {ticker: summaries[ticker] for ticker in ticker_list if ticker in summaries}
    return TickerEventSummariesResponse(summaries=ordered)


def _get_ticker_event_details_sync(tickers: str) -> TickerEventDetailsResponse:
    """Batch-load full deterministic event details (including the event list) for views like Portfolio Pulse."""
    gw = get_data_gateway()
    ticker_list = _parse_ticker_list(tickers)

    if not ticker_list:
        return TickerEventDetailsResponse(summaries={})

    today = datetime.now().strftime("%Y-%m-%d")
    summaries: dict[str, object] = {}

    def _load_one(ticker: str):
        try:
            return ticker, get_ticker_event_summary(gw, ticker, as_of_date=today)
        except Exception:
            return ticker, None

    max_workers = min(4, len(ticker_list))
    results = []
    if max_workers <= 1:
        results = [_load_one(ticker) for ticker in ticker_list]
    else:
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ticker-event-detail-batch") as executor:
            futures = {executor.submit(_load_one, ticker): ticker for ticker in ticker_list}
            for future in as_completed(futures):
                results.append(future.result())

    for ticker, summary in results:
        if summary is not None:
            summaries[ticker] = summary

    ordered = {ticker: summaries[ticker] for ticker in ticker_list if ticker in summaries}
    return TickerEventDetailsResponse(summaries=ordered)


# Both routes below are open to anyone, even logged out. Only a real admin
# (is_admin is True, not just truthy) sees steps and resources as stored,
# cost (`usage`) included; the UI only shows cost to admins (ReportViewer
# canViewCost). Report-level cost fields from get_reports_with_scores never
# reach the reply because ReportData has no such fields.
def _is_admin(user: object) -> bool:
    return getattr(user, "is_admin", False) is True


# Non-admins (logged out or normal users) get the same allowlist as share
# links (owner decision 2026-11-17): no prompts (message_preview), tool args or
# tool calls, and no observation_preview / extra, which hold raw tool and
# provider errors naming internal hosts (info-service, LiteLLM). A failed step
# keeps its place in the timeline, with a fixed line instead of the
# exception-built output. Stored order is kept, as admins see it.
def _steps_for_viewer(steps: object, include_cost: bool) -> list:
    steps = steps if isinstance(steps, list) else []
    if include_cost:
        return steps
    return [public_step(step, FAILED_STEP_PREVIEW) for step in steps if isinstance(step, dict)]


# Resources carry the raw tool_output / tool_output_preview (a failed tool's
# "500 Server Error for url: http://info-internal:9000/...") and the full
# tool_input; non-admins get title, public url, type and dates only.
def _resources_for_viewer(resources: object, is_admin: bool) -> list:
    if is_admin:
        return resources if isinstance(resources, list) else []
    return public_resources(resources)


# Fields copied as stored from a report_service report dict into ReportData.
# Listed explicitly (rather than ReportData(**v)) so the report-level cost and
# token fields report_service also returns (cost_usd, input_tokens, ...) can
# never reach the reply, even if ReportData later grows such a field. The
# valuation fields were missing here before, so the valuation bridge and
# sensitivity panels were empty after a reload or on a past run.
_REPORT_FIELDS = (
    "content", "score", "score_label", "analysis_date", "generated_at", "days_ago",
    "models_used", "bull_viewpoint", "bear_viewpoint", "risky_viewpoint",
    "safe_viewpoint", "neutral_viewpoint", "tps_plan",
    "expected_return_pct", "bear_case_return_pct", "bull_case_return_pct",
    "current_price", "currency",
    "fair_value_bear", "fair_value_base", "fair_value_bull", "current_discount_pct",
    "valuation_conviction", "valuation_key_assumptions", "valuation_summary",
    "valuation_bridge", "valuation_sensitivity", "dcf", "pe_comps", "ev_ebitda",
)


def _report_data(v: dict, include_cost: bool) -> ReportData:
    """One stored report as the public ticker routes return it."""
    return ReportData(
        **{field: v.get(field) for field in _REPORT_FIELDS},
        key_takeaways=v.get("key_takeaways") or [],
        tps_levels=tps_levels(v.get("tps_plan")),
        resources=_resources_for_viewer(v.get("resources"), include_cost),
        agent_steps=_steps_for_viewer(v.get("agent_steps"), include_cost),
    )


def _get_ticker_page_sync(ticker: str, include_cost: bool = False) -> TickerPageData:
    """Sync implementation of ticker page data (runs in thread pool to avoid blocking event loop)."""
    gw = get_data_gateway()

    try:
        quote_data = gw.get_quote(ticker)
    except QuoteProviderUnavailable:
        # Provider down: say so instead of 404, which reads as "this ticker doesn't exist" (T-203).
        raise quote_provider_unavailable_error()
    if not quote_data or not isinstance(quote_data, dict):
        raise HTTPException(
            status_code=404,
            detail=f"Ticker '{ticker}' not found. Check the symbol and try again.",
        )
    quote = TickerQuote(**quote_data)

    is_generating = False
    generation_analysis_run_id = None
    try:
        from services.data_cache import get_running_analysis_run_id_for_ticker
        generation_analysis_run_id = get_running_analysis_run_id_for_ticker("ticker", ticker)
        if generation_analysis_run_id is not None:
            is_generating = True
    except Exception as e:
        logging.getLogger(__name__).warning("Error checking cache for running analysis: %s", e)

    latest_run = gw.get_latest_execution_for_ticker(ticker)
    if is_generating and generation_analysis_run_id is not None:
        latest_analysis_run_id = generation_analysis_run_id
        latest_date = latest_run[1] if latest_run else None
        if latest_date is None:
            latest_date = "Generating..."
    elif latest_run:
        latest_analysis_run_id, latest_date = latest_run
    else:
        latest_analysis_run_id = None
        latest_date = None
    latest_reports = {}
    latest_reports_with_scores = {}
    latest_reports_with_scores_raw = {}
    latest_recommendation = None
    report_days_ago = None

    if latest_analysis_run_id is not None:
        latest_reports = gw.get_reports_for_run(latest_analysis_run_id, execution_type="ticker")
        latest_reports_with_scores_raw = gw.get_reports_with_scores(latest_analysis_run_id, execution_type="ticker")
        latest_reports_with_scores = {
            k: _report_data(v, include_cost)
            for k, v in latest_reports_with_scores_raw.items()
        }
        first_report = next(iter(latest_reports_with_scores_raw.values()), {})
        report_days_ago = first_report.get('days_ago')
        _source, _meta = pick_recommendation_meta(latest_reports_with_scores_raw)
        if _source:
            latest_recommendation = Recommendation(
                recommendation=_meta["recommendation"],
                # Same report as the recommendation, so a SELL from one report is never
                # shown with another report's confidence (T-129).
                confidence=_extract_confidence(_meta),
                source=_source,
                date=latest_date or ""
            )

    historical = gw.get_historical_analyses(ticker)
    historical_analyses = []
    reports_by_run = {}
    for h in historical:
        reports_with_scores = gw.get_reports_with_scores(h["analysis_run_id"], execution_type="ticker")
        reports_by_run[h["analysis_run_id"]] = reports_with_scores
        rec = pick_recommendation_meta(reports_with_scores)[1].get("recommendation")
        historical_analyses.append(HistoricalAnalysis(
            analysis_run_id=h["analysis_run_id"],
            date=h["date"],
            available_reports=h["available_reports"],
            recommendation=rec
        ))

    # History is completed runs, newest first by created_at then id, so the
    # previous run is the entry right after the shown one. While generating,
    # the shown run is the unfinished one and has nothing settled to compare.
    run_comparison = None
    if not is_generating and latest_analysis_run_id is not None:
        run_ids = [h["analysis_run_id"] for h in historical]
        if latest_analysis_run_id in run_ids:
            idx = run_ids.index(latest_analysis_run_id)
            if idx + 1 < len(historical):
                previous = historical[idx + 1]
                diff = diff_run_reports(
                    latest_reports_with_scores_raw,
                    reports_by_run.get(previous["analysis_run_id"]),
                    previous_run_id=previous["analysis_run_id"],
                    previous_date=previous.get("date"),
                )
                if diff is not None:
                    run_comparison = RunComparison(**diff)

    investment_plan_meta = latest_reports_with_scores_raw.get("investment_plan") or {}
    expected_return_pct = investment_plan_meta.get("expected_return_pct")
    bear_case_return_pct = investment_plan_meta.get("bear_case_return_pct")
    bull_case_return_pct = investment_plan_meta.get("bull_case_return_pct")

    # No link while a run is generating: latest_analysis_run_id is then the
    # running run, whose share link answers 404 until it completes (T-378) and
    # stays dead if it fails; and a link to the older completed run would not
    # match the partial sections the card is showing (T-379).
    if is_generating or not latest_analysis_run_id:
        share_url = None
    else:
        share_url = get_share_url(latest_analysis_run_id)

    return TickerPageData(
        ticker=ticker,
        quote=quote,
        recommendation=latest_recommendation,
        report_run_id=latest_analysis_run_id,
        report_date=latest_date,
        report_days_ago=report_days_ago,
        reports=latest_reports,
        reports_with_scores=latest_reports_with_scores,
        historical_analyses=historical_analyses,
        has_reports=latest_analysis_run_id is not None,
        is_generating=is_generating,
        generation_analysis_run_id=generation_analysis_run_id,
        expected_return_pct=expected_return_pct,
        bear_case_return_pct=bear_case_return_pct,
        bull_case_return_pct=bull_case_return_pct,
        share_url=share_url,
        run_comparison=run_comparison,
    )


@router.get("/widgets", response_model=WidgetsResponse, responses=WIDGETS_RESPONSES)
async def get_ticker_widgets(
    tickers: Optional[str] = Query(None, description=_TICKERS_QUERY_DESCRIPTION),
    date: Optional[str] = Query(None, description="Date (YYYY-MM-DD) for report filter; default: today's date in UTC"),
    only_date: bool = Query(False, description="When set with no tickers: return only tickers with reports for the given date (no major-stocks list)"),
    recent_days: Optional[int] = Query(None, ge=1, le=30, description="When only_date: include reports from the last N days ending at date"),
    latest_analyzed: bool = Query(False, description="When true with no tickers: return latest analyzed tickers overall, newest first"),
    include_events: bool = Query(True, description="When false: skip event summary enrichment for faster list loads"),
    limit: Optional[int] = Query(None, description="When only_date: max number of widgets to return (paginated)"),
    offset: int = Query(0, description="When only_date and limit: pagination offset"),
):
    """Get widget data for tickers. Uses cached batch quote fetch for speed. Runs in thread pool (non-blocking)."""
    if tickers:
        # Checked here, outside the try below, so a 422 isn't turned into a 500.
        parsed = _parse_ticker_list(tickers)
        if not parsed:
            # e.g. "," -- the caller asked for specific tickers and named none;
            # don't silently swap in the default major-stocks list.
            return WidgetsResponse(widgets=[])
        tickers = ",".join(parsed)
    # Checked here too: a bad date reached strptime in the report service and came
    # back as a 500 (with recent_days) or a silent empty list (without it).
    if date is not None and not is_strict_iso_date(date):
        raise HTTPException(status_code=422, detail=WIDGETS_BAD_DATE_DETAIL)
    try:
        return await asyncio.to_thread(
            _get_ticker_widgets_sync,
            tickers,
            date,
            only_date,
            limit,
            offset,
            recent_days,
            latest_analyzed,
            include_events,
        )
    except Exception:
        # Exception text can name internal hosts or DB details; keep it in the server log.
        logger.exception("get_ticker_widgets failed")
        raise HTTPException(status_code=500, detail="Failed to load widget data")


@router.get("/event-summaries", response_model=TickerEventSummariesResponse, responses=TICKER_LIST_RESPONSES)
async def get_ticker_event_summaries(
    tickers: str = Query(..., description=_TICKERS_QUERY_DESCRIPTION),
):
    """Batch deterministic event summaries for list views. Loaded lazily by the recent tab."""
    # Checked here, outside the try below, so a 422 isn't turned into a 500.
    tickers = ",".join(_parse_ticker_list(tickers))
    try:
        return await asyncio.to_thread(_get_ticker_event_summaries_sync, tickers)
    except Exception:
        # Exception text can name internal hosts or DB details; keep it in the server log.
        logger.exception("get_ticker_event_summaries failed")
        raise HTTPException(status_code=500, detail="Failed to load event summaries")


@router.get("/events-batch", response_model=TickerEventDetailsResponse, responses=TICKER_LIST_RESPONSES)
async def get_ticker_event_details_batch(
    tickers: str = Query(..., description=_TICKERS_QUERY_DESCRIPTION),
):
    """Batch full deterministic event details (event list included) for views that render a portfolio's events at once."""
    # Checked here, outside the try below, so a 422 isn't turned into a 500.
    tickers = ",".join(_parse_ticker_list(tickers))
    try:
        return await asyncio.to_thread(_get_ticker_event_details_sync, tickers)
    except Exception:
        # Exception text can name internal hosts or DB details; keep it in the server log.
        logger.exception("get_ticker_event_details_batch failed")
        raise HTTPException(status_code=500, detail="Failed to load event details")


@router.get("/{ticker}/reports/{analysis_run_id}")
async def get_ticker_reports_for_run(
    ticker: str,
    analysis_run_id: int,
    current_user=Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    """Get reports_with_scores for a specific historical run by analysis_run_id. Experimental. Views are recorded for creator rewards when user is logged in."""
    ticker = ticker.upper()
    # Same pool reason as get_ticker_page: don't hold the auth lookup's connection
    # while _fetch opens its own sessions; record_view below reconnects on demand.
    db.close()
    gw = get_data_gateway()
    is_admin = viewer_is_admin(current_user)

    def _fetch():
        # Execution ids are a shared counter across every execution type, so a bare
        # id lookup let anyone (even logged out) walk /reports/1, /2, ... and read
        # other users' daily_digest briefs, or an MSFT run under the AAPL URL.
        # get_analysis_run_for_date only matches a ticker-analysis execution whose
        # subject is this ticker; anything else is treated as "not found".
        # Unfinished runs (half-written, no decision, maybe refunded) open for
        # admins only; this route allows logged-out callers.
        if not gw.get_analysis_run_for_date(
            ticker, str(analysis_run_id), include_unfinished=is_admin
        ):
            return None
        scores_raw = gw.get_reports_with_scores(analysis_run_id, execution_type="ticker")
        if not scores_raw:
            return None
        # Only a finished run earns its creator view rewards. Non-admins can only
        # reach completed runs here; an admin may be looking at a failed or running
        # (maybe refunded) one, so ask again without include_unfinished.
        completed = (not is_admin) or bool(
            gw.get_analysis_run_for_date(ticker, str(analysis_run_id))
        )
        return {
            k: _report_data(v, is_admin)
            for k, v in scores_raw.items()
        }, completed

    try:
        fetched = await asyncio.to_thread(_fetch)
        if fetched is None:
            raise HTTPException(status_code=404, detail="No reports found for this run")
        result, completed = fetched
        if completed and current_user is not None:
            # A reward bookkeeping failure must never cost the reader their report.
            try:
                token_service.record_view(analysis_run_id, current_user.id, db)
            except Exception:
                logger.exception("record_view failed for run %s", analysis_run_id)
        return result
    except HTTPException:
        raise
    except Exception:
        # Raw exception text can carry SQL or file paths; keep it in the server log.
        logging.getLogger(__name__).exception("get_ticker_reports_for_run failed")
        raise HTTPException(status_code=500, detail="Failed to load reports")


@router.get("/{ticker}", response_model=TickerPageData)
async def get_ticker_page(
    ticker: str,
    current_user=Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    """Get complete ticker page data. Accessible without authentication. Runs in thread pool (non-blocking). Views are recorded for creator rewards when user is logged in."""
    ticker = ticker.upper()
    # The auth lookup left this session holding a pooled connection, which would stay
    # checked out for the whole (slow) page build while _get_ticker_page_sync opens its
    # own sessions -- two connections per request. Under overlapping polls that exhausted
    # the pool (QueuePool limit reached, 2026-10-14). close() hands the connection back;
    # the session reconnects on demand for record_view below, and current_user stays
    # readable because close() detaches without expiring.
    db.close()
    try:
        result = await asyncio.to_thread(_get_ticker_page_sync, ticker, _is_admin(current_user))
        if result.report_run_id is not None and current_user is not None:
            try:
                token_service.record_view(result.report_run_id, current_user.id, db)
            except Exception:
                pass
        if result.report_run_id is not None and current_user is not None:
            try:
                result = result.model_copy(
                    update={
                        "report_view_count": token_service.get_view_count(result.report_run_id, db),
                        "report_earned_tokens": token_service.get_run_earned_tokens(result.report_run_id, db),
                    }
                )
            except Exception:
                pass
        return result
    except HTTPException:
        raise
    except Exception:
        # The exception text can name internal hosts or DB details; this route is public.
        logger.exception("Failed to load ticker page for %s", ticker)
        raise HTTPException(status_code=500, detail="Failed to load ticker page")
