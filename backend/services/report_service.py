"""Service to read and write reports via SQLite."""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any

from ai_engine.llm_usage import set_cost
from ai_engine.tradingagents.agents.utils.trace_utils import sort_agent_steps
from services.cost_facts import known_cost, parse_metadata, unknown_call_count
from utils.dates import is_strict_iso_date
from utils.time_utils import as_utc

logger = logging.getLogger(__name__)

from database import SessionLocal
from models.db_models import Report, Execution, AnalysisJob


def update_execution_status(
    execution_id: int,
    status: str,
    error_message: Optional[str] = None,
    completed_at: Optional[datetime] = None,
) -> None:
    """
    Update execution status. Creates its own DB session.
    
    Args:
        execution_id: The execution ID to update
        status: One of 'running', 'completed', 'failed'
        error_message: Optional error message for failed executions
        completed_at: Optional completion timestamp (defaults to now if not provided and status is completed/failed)
    """
    db = SessionLocal()
    try:
        execution = db.query(Execution).filter(Execution.id == execution_id).first()
        if execution:
            execution.status = status  # type: ignore
            if error_message is not None:
                execution.error_message = error_message  # type: ignore
            if completed_at is not None:
                execution.completed_at = completed_at  # type: ignore
            elif status in ("completed", "failed"):
                # Auto-set completed_at if not provided
                execution.completed_at = datetime.utcnow()  # type: ignore
            if status in ("completed", "failed"):
                job = db.get(AnalysisJob, execution_id)
                if job:
                    job.active_key = None
            db.commit()
            logger.debug(
                "Execution status updated execution_id=%s status=%s",
                execution_id, status,
            )
        else:
            logger.warning(
                "Execution not found for status update execution_id=%s",
                execution_id,
            )
    except Exception as e:
        logger.exception(
            "Failed to update execution status execution_id=%s status=%s error=%s",
            execution_id, status, e,
        )
        db.rollback()
        raise
    finally:
        db.close()


def aggregate_llm_usage_from_reports(execution_id: int, db: Optional[Any] = None) -> Dict[str, Any]:
    """
    Aggregate LLM usage statistics from all reports for an execution.
    
    Returns a dict with:
        - input_tokens: Total input tokens across all reports
        - output_tokens: Total output tokens across all reports
        - total_tokens: Total tokens (input + output)
        - cost_usd: Total cost in USD, or None when any report had an unpriced model
        - known_cost_usd / unknown_cost_calls: only when cost_usd is None (see llm_usage.set_cost)
        - models_used: Dict with provider and model info (from first report)
        - report_count: Number of reports with usage data
    """
    should_close = False
    if db is None:
        db = SessionLocal()
        should_close = True
    
    try:
        reports = (
            db.query(Report)
            .filter(Report.execution_id == execution_id)
            .all()
        )
        
        total_input = 0
        total_output = 0
        known_total = 0.0
        unknown_calls = 0
        models_used = None
        report_count = 0
        
        for report in reports:
            if not report.metadata_json:
                continue
            
            try:
                metadata = json.loads(report.metadata_json)
            except Exception:
                continue
            
            # Extract token counts
            input_tokens = metadata.get("input_tokens")
            output_tokens = metadata.get("output_tokens")
            
            if input_tokens is not None:
                total_input += int(input_tokens)
                report_count += 1
            if output_tokens is not None:
                total_output += int(output_tokens)
            # A report whose model had no price stores cost_usd None. Adding only the
            # priced reports would store a partial sum in Usage metadata as if it were
            # the full price, so the total stays unknown and keeps the priced part apart.
            known_total += known_cost(metadata)
            unknown_calls += unknown_call_count(metadata)
            
            # Capture models_used from first report that has it
            if models_used is None and metadata.get("models_used"):
                models_used = metadata["models_used"]
        
        result = {
            "input_tokens": total_input,
            "output_tokens": total_output,
            "total_tokens": total_input + total_output,
            "models_used": models_used,
            "report_count": report_count,
        }
        set_cost(result, known_total, unknown_calls)
        return result
    finally:
        if should_close:
            db.close()


def _date_part(run_id_or_date: Optional[str]) -> Optional[str]:
    """Extract YYYY-MM-DD from run id (YYYY-MM-DD_HH-MM-SS) or return as-is if already date-only."""
    if not run_id_or_date:
        return None
    if "_" in run_id_or_date:
        return run_id_or_date.split("_")[0]
    return run_id_or_date


def _days_ago(report_date: Optional[str], generated_at: Optional[str]) -> Optional[int]:
    ref = None
    if generated_at:
        try:
            ref = as_utc(datetime.fromisoformat(generated_at.replace("Z", "+00:00")))
        except Exception:
            pass
    if ref is None and report_date:
        try:
            date_part = _date_part(report_date)
            if date_part:
                ref = datetime.strptime(date_part, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except Exception:
            pass
    if ref is None:
        return None
    return max(0, (datetime.now(timezone.utc) - ref).days)


def _report_row_to_dict(row: Report, date: str) -> Dict[str, Any]:
    """Convert a Report row to the dict format expected by callers."""
    meta = parse_metadata(row.metadata_json)
    content = row.content or ""
    analysis_date = meta.get("analysis_date") or date
    key_takeaways = meta.get("key_takeaways") or []
    out = {
        "content": content,
        "score": meta.get("score"),
        "score_label": meta.get("score_label"),
        "key_takeaways": key_takeaways,
        "analysis_date": analysis_date,
        "generated_at": meta.get("generated_at"),
        # One call: _days_ago already falls back to analysis_date when generated_at
        # is missing or bad. An `or` fallback here treated a valid 0 as missing.
        "days_ago": _days_ago(analysis_date, meta.get("generated_at")),
        "recommendation": meta.get("recommendation"),
        "expected_return_pct": meta.get("expected_return_pct"),
        "bear_case_return_pct": meta.get("bear_case_return_pct"),
        "bull_case_return_pct": meta.get("bull_case_return_pct"),
        "current_price": meta.get("current_price"),
        "currency": meta.get("currency"),
        "confidence": meta.get("confidence"),
        "models_used": meta.get("models_used"),
        "input_tokens": meta.get("input_tokens"),
        "output_tokens": meta.get("output_tokens"),
        "total_tokens": meta.get("total_tokens"),
        "cost_usd": meta.get("cost_usd"),
    }
    if meta.get("fair_value_bear") is not None:
        out["fair_value_bear"] = meta.get("fair_value_bear")
    if meta.get("fair_value_base") is not None:
        out["fair_value_base"] = meta.get("fair_value_base")
    if meta.get("fair_value_bull") is not None:
        out["fair_value_bull"] = meta.get("fair_value_bull")
    if meta.get("current_discount_pct") is not None:
        out["current_discount_pct"] = meta.get("current_discount_pct")
    if meta.get("valuation_conviction") is not None:
        out["valuation_conviction"] = meta.get("valuation_conviction")
    if meta.get("valuation_key_assumptions") is not None:
        out["valuation_key_assumptions"] = meta.get("valuation_key_assumptions")
    if meta.get("valuation_summary") is not None:
        out["valuation_summary"] = meta.get("valuation_summary")
    if meta.get("valuation_bridge") is not None:
        out["valuation_bridge"] = meta.get("valuation_bridge")
    if meta.get("valuation_sensitivity") is not None:
        out["valuation_sensitivity"] = meta.get("valuation_sensitivity")
    if meta.get("dcf") is not None:
        out["dcf"] = meta.get("dcf")
    if meta.get("pe_comps") is not None:
        out["pe_comps"] = meta.get("pe_comps")
    if meta.get("ev_ebitda") is not None:
        out["ev_ebitda"] = meta.get("ev_ebitda")
    if meta.get("bull_viewpoint") is not None:
        out["bull_viewpoint"] = meta["bull_viewpoint"]
    if meta.get("bear_viewpoint") is not None:
        out["bear_viewpoint"] = meta["bear_viewpoint"]
    if meta.get("risky_viewpoint") is not None:
        out["risky_viewpoint"] = meta["risky_viewpoint"]
    if meta.get("safe_viewpoint") is not None:
        out["safe_viewpoint"] = meta["safe_viewpoint"]
    if meta.get("neutral_viewpoint") is not None:
        out["neutral_viewpoint"] = meta["neutral_viewpoint"]
    if meta.get("tps_plan") is not None:
        out["tps_plan"] = meta["tps_plan"]
    out["resources"] = meta.get("resources") or []
    out["agent_steps"] = sort_agent_steps(meta.get("agent_steps") or [])
    return out


# final_trade_decision only exists on old runs and its score is the decision
# itself, so the email's score table already leaves it out; the diff does too.
_NOT_COMPARED_REPORTS = {"final_trade_decision"}


def report_display_name(report_type: str) -> str:
    """Reader-facing section name, the same wording the report email uses."""
    name = report_type.replace("_", " ").title().replace(" Report", "")
    return "Research" if name == "Investment Plan" else name


def _run_call(reports: Optional[Dict[str, Dict[str, Any]]]) -> Optional[str]:
    from ai_engine.report_meta import pick_recommendation_meta

    call = pick_recommendation_meta(reports)[1].get("recommendation")
    if not call:
        return None
    return str(call).strip().upper() or None


def _scored_reports(reports: Optional[Dict[str, Dict[str, Any]]]) -> Dict[str, Optional[float]]:
    """{report_type: score or None} for every compared section of a run."""
    from ai_engine.processing.numbers import to_finite_float

    out: Dict[str, Optional[float]] = {}
    for report_type, data in (reports or {}).items():
        if report_type in _NOT_COMPARED_REPORTS or not isinstance(data, dict):
            continue
        out[report_type] = to_finite_float(data.get("score"))
    return out


def diff_run_reports(
    current_reports: Optional[Dict[str, Dict[str, Any]]],
    previous_reports: Optional[Dict[str, Dict[str, Any]]],
    *,
    previous_run_id: Optional[int] = None,
    previous_date: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """What changed between two runs' reports (both as get_reports_with_scores returns them).

    Returns None when there is no earlier run (or it has no reports): a first
    run has nothing to compare with, and "changed from nothing" would be a guess.

    Never guesses a change: a section whose score is missing in either run gets
    no arrow, and a section that exists in only one run is listed as new / not
    in this run rather than as a move from 0.
    """
    if not previous_reports or current_reports is None:
        return None
    current_call = _run_call(current_reports)
    previous_call = _run_call(previous_reports)
    current_scores = _scored_reports(current_reports)
    previous_scores = _scored_reports(previous_reports)

    score_changes = []
    for report_type, current in current_scores.items():
        if report_type not in previous_scores:
            continue
        previous = previous_scores[report_type]
        if current is None or previous is None or current == previous:
            continue
        score_changes.append({
            "report_type": report_type,
            "name": report_display_name(report_type),
            "previous": previous,
            "current": current,
        })
    new_reports = [r for r in current_scores if r not in previous_scores]
    dropped_reports = [r for r in previous_scores if r not in current_scores]

    return {
        "previous_run_id": previous_run_id,
        "previous_date": previous_date,
        "previous_call": previous_call,
        "current_call": current_call,
        # Only a real flip counts: a run with no call is not "changed to nothing".
        "call_changed": bool(current_call and previous_call and current_call != previous_call),
        # Separate flag because "not changed" is not "the same": a run saved after the
        # Research Manager's structured answer failed has no call at all.
        "call_unchanged": bool(current_call and previous_call and current_call == previous_call),
        "score_changes": score_changes,
        "new_reports": [{"report_type": r, "name": report_display_name(r)} for r in new_reports],
        "dropped_reports": [{"report_type": r, "name": report_display_name(r)} for r in dropped_reports],
    }


_EMPTY = {
    "content": None, "score": None, "score_label": None, "key_takeaways": [],
    "analysis_date": None, "generated_at": None, "days_ago": None,
    "recommendation": None, "expected_return_pct": None, "bear_case_return_pct": None,
    "bull_case_return_pct": None, "current_price": None, "currency": None, "confidence": None,
}


def save_report(
    execution_id: int,
    report_type: str,
    content: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """Save or upsert a report by (execution_id, report_type)."""
    meta = metadata or {}
    metadata_json = json.dumps(meta) if meta else None
    db = SessionLocal()
    try:
        row = (
            db.query(Report)
            .filter(
                Report.execution_id == execution_id,
                Report.report_type == report_type,
            )
            .first()
        )
        if row:
            row.content = content or ""
            row.metadata_json = metadata_json
            action = "updated"
        else:
            row = Report(
                execution_id=execution_id,
                report_type=report_type,
                content=content or "",
                metadata_json=metadata_json,
            )
            db.add(row)
            action = "inserted"
        db.commit()
        logger.debug(
            "Report %s execution_id=%s report_type=%s",
            action, execution_id, report_type,
        )
    except Exception as e:
        logger.exception(
            "Failed to save report execution_id=%s report_type=%s error=%s",
            execution_id, report_type, e,
        )
        raise
    finally:
        db.close()


class ReportService:
    """Service to read reports from SQLite database."""

    def __init__(self) -> None:
        pass

    def get_latest_execution(
        self,
        execution_type: str,
        subject_type: str,
        subject_id: str,
        exclude_execution_id: Optional[int] = None,
    ) -> Optional[tuple[int, str]]:
        """Return (execution_id, date_display) for the most recent COMPLETED run, or None.

        Failed and cancelled runs are kept for audit and still hold whatever partial
        reports they wrote before stopping. Picking them as "latest" made one failed
        AAPL run hide the last good report on the dashboard, reports API, ticker page,
        chat agent and daily brief. Live progress of a running analysis comes from the
        status route / websocket, not from here.

        ``exclude_execution_id`` lets a new analysis ask for its *previous* run
        (to build on prior reports) without ever getting itself back. The status
        filter already skips a run that is still running; this keeps that explicit.
        """
        db = SessionLocal()
        try:
            query = db.query(Execution.id, Execution.created_at).filter(
                Execution.execution_type == execution_type,
                Execution.subject_type == subject_type,
                Execution.subject_id == subject_id,
                Execution.status == "completed",
            )
            if exclude_execution_id is not None:
                query = query.filter(Execution.id != exclude_execution_id)
            row = query.order_by(Execution.created_at.desc(), Execution.id.desc()).first()
            if not row:
                return None
            ex_id, created = row
            date_display = created.strftime("%Y-%m-%d %H:%M") if created else str(ex_id)
            return (ex_id, date_display)
        finally:
            db.close()

    def get_latest_execution_for_ticker(
        self, ticker: str, exclude_execution_id: Optional[int] = None
    ) -> Optional[tuple[int, str]]:
        """Return (execution_id, date_display) for the latest completed ticker run, or None."""
        return self.get_latest_execution(
            "ticker", "ticker", ticker.upper(), exclude_execution_id=exclude_execution_id
        )

    def get_latest_widget_data_for_tickers(
        self, tickers: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Return latest completed execution + parsed reports for each ticker in one batched read.

        Same rule as get_latest_execution: a failed or cancelled run's partial
        reports must not replace the last good one on the dashboard widgets.
        """
        normalized_tickers: List[str] = []
        seen: set[str] = set()
        for ticker in tickers:
            ticker_upper = str(ticker).strip().upper()
            if ticker_upper and ticker_upper not in seen:
                normalized_tickers.append(ticker_upper)
                seen.add(ticker_upper)
        if not normalized_tickers:
            return {}

        db = SessionLocal()
        try:
            execution_rows = (
                db.query(Execution.id, Execution.subject_id, Execution.created_at)
                .filter(
                    Execution.execution_type == "ticker",
                    Execution.subject_type == "ticker",
                    Execution.subject_id.in_(normalized_tickers),
                    Execution.status == "completed",
                )
                .order_by(
                    Execution.subject_id.asc(),
                    Execution.created_at.desc(),
                    Execution.id.desc(),
                )
                .all()
            )

            latest_by_ticker: Dict[str, tuple[int, Optional[datetime]]] = {}
            for execution_id, subject_id, created_at in execution_rows:
                ticker_upper = str(subject_id).upper()
                if ticker_upper not in latest_by_ticker:
                    latest_by_ticker[ticker_upper] = (int(execution_id), created_at)
                if len(latest_by_ticker) >= len(normalized_tickers):
                    break

            if not latest_by_ticker:
                return {}

            execution_to_date: Dict[int, str] = {}
            execution_to_ticker: Dict[int, str] = {}
            execution_ids: List[int] = []
            result: Dict[str, Dict[str, Any]] = {}
            for ticker_upper, (execution_id, created_at) in latest_by_ticker.items():
                execution_ids.append(execution_id)
                date_display = created_at.strftime("%Y-%m-%d %H:%M") if created_at else str(execution_id)
                execution_to_date[execution_id] = date_display
                execution_to_ticker[execution_id] = ticker_upper
                result[ticker_upper] = {
                    "execution_id": execution_id,
                    "report_date": date_display,
                    "reports_with_scores": {},
                }

            report_rows = (
                db.query(Report)
                .filter(Report.execution_id.in_(execution_ids))
                .all()
            )
            for report in report_rows:
                date_display = execution_to_date.get(report.execution_id, "")
                report_dict = _report_row_to_dict(report, date_display)
                ticker_upper = execution_to_ticker.get(report.execution_id)
                if ticker_upper is not None:
                    result[ticker_upper]["reports_with_scores"][report.report_type] = report_dict

            return result
        finally:
            db.close()

    def has_report_for_date(self, ticker: str, date: str) -> bool:
        """date is YYYY-MM-DD; True if a run that day has reports and did not fail.

        The major-stocks sync uses this to decide whether to start a run. A
        failed run (often with a half-written report) must not count, or a
        ticker whose only run that day failed is skipped until tomorrow. A
        still-running run does count, so the sync does not start a duplicate.
        """
        db = SessionLocal()
        try:
            from sqlalchemy import func
            return (
                db.query(Report)
                .join(Execution, Report.execution_id == Execution.id)
                .filter(
                    Execution.execution_type == "ticker",
                    Execution.subject_id == ticker.upper(),
                    Execution.status != "failed",
                    func.date(Execution.created_at) == date,
                )
                .limit(1)
                .count()
            ) > 0
        finally:
            db.close()

    def get_tickers_with_reports_for_date(self, date: str) -> List[str]:
        """date is YYYY-MM-DD; returns tickers with a completed run that day.

        Failed runs are skipped: listing a ticker whose only run that day failed
        sends the reader to a partial (or empty) report for that date.
        """
        db = SessionLocal()
        try:
            from sqlalchemy import func, distinct
            rows = (
                db.query(distinct(Execution.subject_id))
                .join(Report, Report.execution_id == Execution.id)
                .filter(
                    Execution.execution_type == "ticker",
                    Execution.status == "completed",
                    func.date(Execution.created_at) == date,
                )
                .all()
            )
            return [str(r[0]).upper() for r in rows if r[0]]
        finally:
            db.close()

    def get_tickers_with_reports_for_date_paginated(
        self, date: str, limit: int, offset: int = 0
    ) -> tuple[List[str], int]:
        """Return paginated tickers with a completed run on a specific date."""
        db = SessionLocal()
        try:
            from sqlalchemy import func, distinct
            
            # Get total count
            total_count = (
                db.query(func.count(distinct(Execution.subject_id)))
                .join(Report, Report.execution_id == Execution.id)
                .filter(
                    Execution.execution_type == "ticker",
                    Execution.status == "completed",
                    func.date(Execution.created_at) == date,
                )
                .scalar()
            ) or 0
            
            # Get paginated results
            rows = (
                db.query(distinct(Execution.subject_id))
                .join(Report, Report.execution_id == Execution.id)
                .filter(
                    Execution.execution_type == "ticker",
                    Execution.status == "completed",
                    func.date(Execution.created_at) == date,
                )
                .limit(limit)
                .offset(offset)
                .all()
            )
            tickers = [str(r[0]).upper() for r in rows if r[0]]
            return (tickers, total_count)
        finally:
            db.close()

    def get_reports_for_execution(
        self, execution_id: int, *, execution_type: str
    ) -> Dict[str, Dict[str, Any]]:
        """Return all reports for an execution as {report_type: report_dict}.

        ``execution_type`` is required and must match the execution's own type,
        otherwise nothing is returned. Execution ids are plain integers shared
        by every kind of run, so a route that ever passed a user-supplied id
        here would otherwise hand out a user's private daily_digest (or any
        other non-ticker) reports. Public callers pass "ticker".
        """
        db = SessionLocal()
        try:
            execution = db.query(Execution).filter(Execution.id == execution_id).first()
            if not execution or not execution_type or execution.execution_type != execution_type:
                return {}
            
            date_display = execution.created_at.strftime("%Y-%m-%d") if execution.created_at else ""
            
            reports = (
                db.query(Report)
                .filter(Report.execution_id == execution_id)
                .all()
            )
            
            result = {}
            for report in reports:
                result[report.report_type] = _report_row_to_dict(report, date_display)
            
            return result
        finally:
            db.close()

    def get_reports_for_run(
        self, execution_id: int, *, execution_type: str
    ) -> Dict[str, Optional[str]]:
        """Return all reports for an execution as {report_type: content_string}.

        Same guard as get_reports_for_execution: the execution must be of the
        named type, so a stray id cannot read another kind of run's reports.
        """
        if not execution_type:
            return {}
        db = SessionLocal()
        try:
            reports = (
                db.query(Report)
                .join(Execution, Execution.id == Report.execution_id)
                .filter(
                    Report.execution_id == execution_id,
                    Execution.execution_type == execution_type,
                )
                .all()
            )
            
            result = {}
            for report in reports:
                result[report.report_type] = report.content
            
            return result
        finally:
            db.close()

    def get_reports_with_scores(
        self, execution_id: int, *, execution_type: str
    ) -> Dict[str, Dict[str, Any]]:
        """Return all reports for an execution with full metadata (alias for get_reports_for_execution)."""
        return self.get_reports_for_execution(execution_id, execution_type=execution_type)

    def get_analysis_run_for_date(
        self, ticker: str, date_str: str, *, include_unfinished: bool = False
    ) -> Optional[tuple[int, str]]:
        """Return (execution_id, date_display) for a run of this ticker, or None.

        ``date_str`` is either an analysis_run_id (all digits) or YYYY-MM-DD,
        as documented on GET /api/data/reports/{ticker}?date=. Anything else
        matches nothing. A run id only matches when it belongs to ``ticker``,
        so one ticker's URL cannot be used to read another ticker's run.

        A date only matches completed runs, newest first: a completed morning
        run plus a failed retry later that day must open the completed one.
        A run id also only matches a completed run unless ``include_unfinished``
        is set. Routes set it for admins only: a failed, cancelled or running
        run has half-written sections and no decision, may already be refunded,
        and run ids are easy to step through, so everyone else gets "not found".
        """
        date_str = (date_str or "").strip()
        db = SessionLocal()
        try:
            from sqlalchemy import func
            query = db.query(Execution.id, Execution.created_at).filter(
                Execution.execution_type == "ticker",
                Execution.subject_type == "ticker",
                Execution.subject_id == ticker.upper(),
            )
            # isascii(): str.isdigit() also accepts "²", which int() rejects.
            if date_str.isascii() and date_str.isdigit():
                run_id = int(date_str)
                # Ids past the 64-bit signed limit cannot exist, and binding them
                # raises (SQLite OverflowError, Postgres "integer out of range").
                if run_id > 2**63 - 1:
                    return None
                query = query.filter(Execution.id == run_id)
                if not include_unfinished:
                    query = query.filter(Execution.status == "completed")
            else:
                # Loose spellings like "2026-1-5" never equal func.date(...), so the
                # route would answer 404 "No report found" instead of 400.
                if not is_strict_iso_date(date_str):
                    return None
                query = query.filter(
                    Execution.status == "completed",
                    func.date(Execution.created_at) == date_str,
                )
            row = query.order_by(Execution.created_at.desc(), Execution.id.desc()).first()
            if not row:
                return None
            ex_id, created = row
            date_display = created.strftime("%Y-%m-%d %H:%M") if created else str(ex_id)
            return (ex_id, date_display)
        finally:
            db.close()

    def get_historical_analyses(self, ticker: str) -> List[Dict[str, Any]]:
        """Return the completed analysis runs for a ticker with their available reports.

        Failed and cancelled runs keep partial reports for audit, but listing
        them in the history offers readers a half-written report as a past analysis.
        """
        db = SessionLocal()
        try:
            rows = (
                db.query(Execution.id, Execution.created_at, Report.report_type)
                .join(Report, Report.execution_id == Execution.id)
                .filter(
                    Execution.execution_type == "ticker",
                    Execution.subject_type == "ticker",
                    Execution.subject_id == ticker.upper(),
                    Execution.status == "completed",
                )
                .all()
            )
            
            # Group by execution_id
            by_run: Dict[int, tuple[Optional[Any], List[str]]] = {}
            for ex_id, created, report_type in rows:
                if ex_id not in by_run:
                    by_run[ex_id] = (created, [])
                by_run[ex_id][1].append(report_type)
            
            # Build result list
            result = []
            for ex_id, (created, report_types) in by_run.items():
                date_str = created.strftime("%Y-%m-%d") if created else ""
                date_display = created.strftime("%Y-%m-%d %H:%M") if created else str(ex_id)
                result.append({
                    "analysis_run_id": ex_id,
                    "date": date_str,
                    "date_display": date_display,
                    "available_reports": report_types,
                })
            
            # Newest first by full timestamp, then id. Sorting on the YYYY-MM-DD
            # string alone left same-day runs (event re-runs) in random order,
            # so "the run before this one" could be the later run.
            created_by_id = {ex_id: created for ex_id, (created, _) in by_run.items()}
            result.sort(
                key=lambda x: (created_by_id[x["analysis_run_id"]] or datetime.min, x["analysis_run_id"]),
                reverse=True,
            )

            return result
        finally:
            db.close()

    def get_previous_completed_run(self, current_id: int) -> Optional[tuple[int, str]]:
        """(execution_id, YYYY-MM-DD) of the newest completed run of the same ticker before ``current_id``.

        "Before" is by created_at, then id, so two runs on the same day (an
        event re-run after the morning run) still have a clear order.
        Returns None for a first-ever run or an id that is not a ticker run.
        """
        from sqlalchemy import and_, or_

        db = SessionLocal()
        try:
            current = (
                db.query(Execution)
                .filter(Execution.id == current_id, Execution.execution_type == "ticker")
                .first()
            )
            if current is None or current.created_at is None:
                return None
            row = (
                db.query(Execution.id, Execution.created_at)
                .filter(
                    Execution.execution_type == "ticker",
                    Execution.subject_type == current.subject_type,
                    Execution.subject_id == current.subject_id,
                    Execution.status == "completed",
                    Execution.id != current.id,
                    or_(
                        Execution.created_at < current.created_at,
                        and_(Execution.created_at == current.created_at, Execution.id < current.id),
                    ),
                )
                .order_by(Execution.created_at.desc(), Execution.id.desc())
                .first()
            )
            if not row:
                return None
            ex_id, created = row
            return (ex_id, created.strftime("%Y-%m-%d") if created else "")
        finally:
            db.close()

    def compare_runs(self, current_id: int, previous_id: Optional[int]) -> Optional[Dict[str, Any]]:
        """Call and score changes from run ``previous_id`` to run ``current_id`` (see diff_run_reports).

        None when there is no earlier run to compare with.
        """
        if previous_id is None:
            return None
        current = self.get_reports_with_scores(current_id, execution_type="ticker")
        previous = self.get_reports_with_scores(previous_id, execution_type="ticker")
        previous_date = None
        db = SessionLocal()
        try:
            created = db.query(Execution.created_at).filter(Execution.id == previous_id).scalar()
            if created is not None:
                previous_date = created.strftime("%Y-%m-%d")
        finally:
            db.close()
        return diff_run_reports(
            current, previous, previous_run_id=previous_id, previous_date=previous_date
        )

    def compare_with_previous_run(self, current_id: int) -> Optional[Dict[str, Any]]:
        """compare_runs against the newest completed run before ``current_id``, or None."""
        previous = self.get_previous_completed_run(current_id)
        if previous is None:
            return None
        return self.compare_runs(current_id, previous[0])

    def list_report_dates(self, ticker: str) -> List[str]:
        """Return dates (YYYY-MM-DD, newest first) with a completed run for this ticker.

        Only completed runs count, matching get_analysis_run_for_date, so every
        date listed here opens a report.
        """
        db = SessionLocal()
        try:
            from sqlalchemy import func
            # Wrapping the column as query(distinct(func.date(...))) raised
            # NoSuchColumnError on every call (the /dates route always 500ed);
            # querying the plain expression and calling .distinct() works.
            day = func.date(Execution.created_at)
            rows = (
                db.query(day)
                .join(Report, Report.execution_id == Execution.id)
                .filter(
                    Execution.execution_type == "ticker",
                    Execution.subject_id == ticker.upper(),
                    Execution.status == "completed",
                )
                .distinct()
                .order_by(day.desc())
                .all()
            )
            return [str(r[0]) for r in rows if r[0]]
        finally:
            db.close()

    @staticmethod
    def _completed_tickers_by_latest_run(db, *date_filters):
        """Tickers with a completed run, newest completed run first.

        Count, list and page all reuse this one query so they cannot drift
        apart. Failed runs are left out entirely: the dashboard's "Recently
        analyzed" showed a ticker whose only run failed as an empty card, and
        sorted a ticker by its newer failed run while showing the older
        completed report.
        """
        from sqlalchemy import func

        return (
            db.query(Execution.subject_id, func.max(Execution.created_at).label("latest_created_at"))
            .join(Report, Report.execution_id == Execution.id)
            .filter(
                Execution.execution_type == "ticker",
                Execution.status == "completed",
                *date_filters,
            )
            .group_by(Execution.subject_id)
            .order_by(func.max(Execution.created_at).desc(), Execution.subject_id.asc())
        )

    def _recent_days_query(self, db, end_date: str, days: int):
        from sqlalchemy import func

        end_dt = datetime.strptime(end_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=days - 1)
        return self._completed_tickers_by_latest_run(
            db,
            func.date(Execution.created_at) >= start_dt.strftime("%Y-%m-%d"),
            func.date(Execution.created_at) <= end_date,
        )

    def _latest_analyzed_query(self, db):
        return self._completed_tickers_by_latest_run(db)

    @staticmethod
    def _tickers_from_rows(rows) -> List[str]:
        return [str(r[0]).upper() for r in rows if r[0]]

    @classmethod
    def _page(cls, query, limit: int, offset: int) -> tuple[List[str], int]:
        # order_by(None): the count wraps the grouped query in a subquery and
        # the ordering only costs time there.
        total_count = query.order_by(None).count()
        rows = query.limit(limit).offset(offset).all()
        return (cls._tickers_from_rows(rows), total_count)

    def get_tickers_with_reports_for_recent_days(
        self, end_date: str, days: int
    ) -> List[str]:
        """Return tickers with a completed run in the last N days ending on end_date."""
        db = SessionLocal()
        try:
            return self._tickers_from_rows(self._recent_days_query(db, end_date, days).all())
        finally:
            db.close()

    def get_tickers_with_reports_for_recent_days_paginated(
        self, end_date: str, days: int, limit: int, offset: int = 0
    ) -> tuple[List[str], int]:
        """Paginated tickers with a completed run in the last N days ending on end_date."""
        db = SessionLocal()
        try:
            return self._page(self._recent_days_query(db, end_date, days), limit, offset)
        finally:
            db.close()

    def get_latest_analyzed_tickers(self) -> List[str]:
        """Return tickers with a completed run, newest completed run first."""
        db = SessionLocal()
        try:
            return self._tickers_from_rows(self._latest_analyzed_query(db).all())
        finally:
            db.close()

    def get_latest_analyzed_tickers_paginated(
        self, limit: int, offset: int = 0
    ) -> tuple[List[str], int]:
        """Paginated tickers with a completed run, newest completed run first."""
        db = SessionLocal()
        try:
            return self._page(self._latest_analyzed_query(db), limit, offset)
        finally:
            db.close()

# Made with Bob
