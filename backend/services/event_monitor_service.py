"""Event-driven re-analysis.

A report is a point-in-time artifact: once written, nothing revisits it. This service
watches the deterministic event signal already produced by ``processing/event.py`` and
re-runs the analysis when a ticker's signal is both *high* and *much higher than it was
at the last analysis*. Subscribers are then notified through the existing path --
``analysis_service`` already calls ``notify_subscribers_new_report`` on completion, so
there is deliberately no email code here.

The decision is fully deterministic; no LLM is involved.

The only state this service keeps is ``event_monitor_checks``: when each ticker was last
looked at, so the per-run cap rotates through the whole subscribed universe. The baseline it
compares against is the ``event_score`` each analysis records in its own
``trader_investment_plan`` report metadata (see ``analysis_service._get_analysis_event_meta``),
and the cooldown is the timestamp of the ticker's newest run of any status. So a ticker
analyzed before that recording existed simply has no baseline and is skipped until its next
real analysis -- the repo's "refuse to compute rather than guess" default, and the reason
nothing here needs a backfill.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ai_engine.llm_provider import configured_provider
from ai_engine.processing.numbers import to_finite_float
from config import ALL_ANALYSTS
from models.db_models import AnalysisJob, EventMonitorCheck, Execution, Report, Subscription
from services import token_service

logger = logging.getLogger(__name__)

# The report whose metadata carries each analysis's event signal.
SIGNAL_REPORT_TYPE = "trader_investment_plan"

# Calibrated against the real subscribed universe on 2026-08-13, whose scores were
# 2.25 / 4.50 / 4.50 / 5.00 / 7.50 / 10.25 / 13.50 (median 5.0). ``event_score`` is an
# unbounded *sum* over detected events, so a busy-but-boring ticker outscores an alarming
# one -- IBM's 13.50 was eight events dominated by volatility_compression. A threshold at
# the median would therefore call four of seven tickers "high" on an ordinary day, so the
# bar sits at the top of the observed range instead.
MIN_EVENT_SCORE = 10.0  # "high signal"
# One high-strength new_52w_low is worth 2.5 x 2.0 = 5.0 and a medium price gap 2.0 x 1.5
# = 3.0 (_EVENT_WEIGHT x _STRENGTH_MULTIPLIER in processing/event.py). 4.0 sits above the
# latter so a single mundane event appearing cannot clear the bar on its own.
MIN_SCORE_DELTA = 4.0  # "changed a lot" since the last analysis

# Cost brakes. The cooldown clock is the newest ticker run of *any* status (queued, running,
# completed or failed), so a firing ticker cannot fire again for COOLDOWN_HOURS after the
# run it started -- even when that run failed -- and never gets a second run next to one
# still in flight. Only the baseline score is read from the last *completed* run.
MAX_TICKERS_PER_RUN = 25
COOLDOWN_HOURS = 72

RERUN_RESEARCH_DEPTH = 5


def should_rerun(current_score: float, baseline_score: float) -> Tuple[bool, str]:
    """Decide whether a ticker's event signal warrants a fresh analysis.

    Both conditions must hold: the signal is high *now*, and it climbed materially since
    the baseline. A ticker that was already noisy at the last analysis does not re-fire
    just for staying noisy, and a signal that merely decayed never fires.
    """
    if current_score < MIN_EVENT_SCORE:
        return (False, "low_signal")
    if (current_score - baseline_score) < MIN_SCORE_DELTA:
        return (False, "small_delta")
    return (True, "signal_spike")


_as_float = to_finite_float


IN_FLIGHT_STATUSES = ("queued", "running")

# Written on a run whose ``start_analysis`` raised before anything was queued (the same text
# the user route's ``_fail_analysis`` stores). Such a run did no work and cost nothing, so it
# does not start the cooldown: otherwise one "database is locked" at start-up would hold the
# ticker out of the monitor for COOLDOWN_HOURS for nothing.
START_FAILED_MESSAGE = "Unable to start analysis"


def _counts_for_cooldown():
    """SQL filter for runs that start the cooldown: everything but a failed *start*.

    Spelled as an OR rather than ``~(failed & message == X)`` because a NULL error_message
    would make that whole expression NULL and silently drop ordinary failed runs.
    """
    return or_(
        Execution.status != "failed",
        Execution.error_message.is_(None),
        Execution.error_message != START_FAILED_MESSAGE,
    )


def mark_start_failed(db: Session, analysis_run_id: Optional[int]) -> None:
    """Mark a placeholder run whose start raised as failed, on the caller's session.

    Left alone it stays "running" forever (until startup recovery), and an in-flight run
    holds the ticker in cooldown. Uses the caller's session rather than
    ``report_service.update_execution_status``, which opens its own ``SessionLocal``.
    """
    if analysis_run_id is None:
        return
    # The failed start may have left the session mid-transaction (e.g. "database is locked").
    db.rollback()
    execution = db.get(Execution, analysis_run_id)
    if execution is None or execution.status == "completed":
        return
    execution.status = "failed"
    execution.error_message = START_FAILED_MESSAGE
    execution.completed_at = datetime.utcnow()
    job = db.get(AnalysisJob, analysis_run_id)
    if job is not None:
        job.active_key = None
    db.commit()


def _in_cooldown(last_run_at: Optional[datetime], last_run_status: str, now: datetime) -> bool:
    """The T-313 rule, shared by universe selection and ``check_ticker``."""
    if last_run_status in IN_FLIGHT_STATUSES:
        return True
    return last_run_at is not None and last_run_at > now - timedelta(hours=COOLDOWN_HOURS)


def select_monitor_universe(
    db: Session, *, limit: int = MAX_TICKERS_PER_RUN, now: Optional[datetime] = None
) -> List[str]:
    """Tickers worth monitoring: someone subscribes and there is a report to invalidate.

    Tickers in cooldown are left out before the cap is applied: ``check_ticker`` would only
    skip them, and after a failed re-analysis (which now starts the cooldown) they could
    otherwise fill every place. The rest are ordered least-recently-*checked* first, with
    never-checked tickers ahead, so ``limit`` rotates coverage across runs. Ordering by the
    last completed analysis alone did not rotate: a quiet ticker gets no new analysis, so
    the same head of the list was checked every day and the tail never was.
    """
    now = now or datetime.utcnow()
    subscribed = {
        (ticker or "").strip().upper()
        for (ticker,) in db.query(Subscription.ticker).distinct().all()
    }
    subscribed.discard("")
    if not subscribed:
        return []
    names = sorted(subscribed)

    last_completed = dict(
        db.query(Execution.subject_id, func.max(Execution.created_at))
        .filter(
            Execution.execution_type == "ticker",
            Execution.subject_type == "ticker",
            Execution.status == "completed",
            Execution.subject_id.in_(names),
        )
        .group_by(Execution.subject_id)
        .all()
    )

    # Newest run of any status per ticker, mirroring ``load_last_run`` (same ordering).
    newest_run: Dict[str, Tuple[Optional[datetime], str]] = {}
    for subject_id, created_at, status in (
        db.query(Execution.subject_id, Execution.created_at, Execution.status)
        .filter(
            Execution.execution_type == "ticker",
            Execution.subject_type == "ticker",
            Execution.subject_id.in_(list(last_completed)),
            _counts_for_cooldown(),
        )
        .order_by(Execution.created_at.desc(), Execution.id.desc())
        .all()
    ):
        newest_run.setdefault(subject_id, (created_at, str(status or "")))

    last_checked = dict(
        db.query(EventMonitorCheck.ticker, EventMonitorCheck.last_checked_at)
        .filter(EventMonitorCheck.ticker.in_(list(last_completed)))
        .all()
    )

    candidates = []
    for ticker, completed_at in last_completed.items():
        run_at, run_status = newest_run.get(ticker, (completed_at, ""))
        if _in_cooldown(run_at, run_status, now):
            continue
        checked_at = last_checked.get(ticker)
        candidates.append(
            (checked_at is not None, checked_at or datetime.min, completed_at, ticker)
        )
    candidates.sort()
    return [str(c[3]).upper() for c in candidates[:limit]]


def record_checked(db: Session, ticker: str, checked_at: datetime) -> None:
    """Stamp ``ticker`` as looked at, so the next run's cap moves past it."""
    db.merge(EventMonitorCheck(ticker=ticker.upper(), last_checked_at=checked_at))
    db.commit()


def load_last_analysis(db: Session, ticker: str) -> Optional[Dict[str, Any]]:
    """The ticker's latest completed analysis and the event score it recorded.

    Queried on the caller's session rather than through ``ReportService``, whose helpers each
    open their own ``SessionLocal`` and so would read a different database under test.

    LEFT JOINed so "analyzed but recorded no score" stays distinguishable from "never
    analyzed": the former is a run that predates the recording and gets skipped, not treated
    as a baseline of zero.
    """
    row = (
        db.query(Execution.id, Execution.created_at, Report.metadata_json)
        .outerjoin(
            Report,
            (Report.execution_id == Execution.id)
            & (Report.report_type == SIGNAL_REPORT_TYPE),
        )
        .filter(
            Execution.execution_type == "ticker",
            Execution.subject_type == "ticker",
            Execution.subject_id == ticker.upper(),
            Execution.status == "completed",
        )
        .order_by(Execution.created_at.desc(), Execution.id.desc())
        .first()
    )
    if row is None:
        return None
    execution_id, created_at, metadata_json = row
    try:
        meta = json.loads(metadata_json) if metadata_json else {}
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return {
        "execution_id": int(execution_id),
        "analyzed_at": created_at,
        "event_score": _as_float(meta.get("event_score")),
        "dominant_events": meta.get("dominant_events") or [],
    }


def load_last_run(db: Session, ticker: str) -> Optional[Tuple[Optional[datetime], str]]:
    """``(created_at, status)`` of the ticker's newest run of any status; the cooldown clock.

    Deliberately not filtered on status: a re-analysis that failed (LLM or data outage,
    admin stop) was still paid for, and counting only completed runs let the monitor start
    a fresh full run every weekday until one finally succeeded. The one exception is a run
    that failed to *start* (see ``START_FAILED_MESSAGE``): nothing ran, nothing was paid for.
    """
    row = (
        db.query(Execution.created_at, Execution.status)
        .filter(
            Execution.execution_type == "ticker",
            Execution.subject_type == "ticker",
            Execution.subject_id == ticker.upper(),
            _counts_for_cooldown(),
        )
        .order_by(Execution.created_at.desc(), Execution.id.desc())
        .first()
    )
    return (row[0], str(row[1] or "")) if row is not None else None


def _start_rerun(
    db: Session,
    ticker: str,
    *,
    creator_id: int,
    analysis_date: str,
    analysis_service: Any = None,
) -> Tuple[Optional[int], bool]:
    """Kick off a system-owned analysis. Mirrors ``sync_major_stocks``."""
    if analysis_service is None:
        import app_services

        analysis_service = app_services.get_analysis_service()

    analysis_run_id = token_service.record_analysis_run(creator_id, ticker, db)
    try:
        _returned_run_id, existing = analysis_service.start_analysis(
            ticker=ticker,
            analysis_date=analysis_date,
            analysts=list(ALL_ANALYSTS),
            research_depth=RERUN_RESEARCH_DEPTH,
            llm_provider=configured_provider(),
            progress_callback=None,
            analysis_run_id=analysis_run_id,
        )
    except Exception:
        # Without this the placeholder stays "running" and, as an in-flight run, keeps the
        # ticker out of the monitor until a restart. Re-raised so run_event_monitor counts it
        # as an error and moves on to the next ticker.
        logger.warning(
            "Event monitor could not start re-analysis ticker=%s run_id=%s", ticker, analysis_run_id
        )
        try:
            mark_start_failed(db, analysis_run_id)
        except Exception:
            logger.exception("Event monitor could not mark run failed run_id=%s", analysis_run_id)
            db.rollback()
        raise
    if existing:
        # Something else is already analyzing this ticker/date; drop our placeholder run.
        token_service.delete_execution(analysis_run_id, db)
        return (None, True)
    return (analysis_run_id, False)


def check_ticker(
    db: Session,
    ticker: str,
    *,
    allow_rerun: bool = True,
    gateway: Any = None,
    analysis_service: Any = None,
    as_of_date: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Evaluate one ticker and, when its signal spiked, start a fresh analysis.

    ``allow_rerun=False`` runs everything except the analysis itself, which makes the
    decision path safe to exercise by hand without spending tokens.
    """
    ticker = ticker.upper()
    now = now or datetime.utcnow()
    as_of_date = as_of_date or now.strftime("%Y-%m-%d")
    result: Dict[str, Any] = {"ticker": ticker, "status": "unknown"}

    last = load_last_analysis(db, ticker)
    if last is None:
        result["status"] = "skipped_no_analysis"
        return result

    # The cooldown is the newest run's own age, whatever became of it, so a ticker the
    # monitor just re-analyzed is quiet for COOLDOWN_HOURS without any separate anchor being
    # written. A run still queued or running counts as cooldown whatever its age, so no
    # second run starts next to it (startup recovery marks abandoned runs failed, so this
    # cannot hold a ticker forever).
    last_run = load_last_run(db, ticker)
    last_run_at, last_run_status = last_run if last_run is not None else (last["analyzed_at"], "")
    if _in_cooldown(last_run_at, last_run_status, now):
        result["status"] = "skipped_cooldown"
        result["last_analyzed_at"] = last_run_at.isoformat() if last_run_at else None
        result["last_run_status"] = last_run_status or None
        return result

    baseline_score = last["event_score"]
    if baseline_score is None:
        # An analysis from before the score was recorded. Guessing a baseline would fabricate
        # a delta, so wait for the next real analysis to supply one.
        result["status"] = "skipped_no_baseline"
        return result

    if gateway is None:
        from data_layer import get_data_gateway

        gateway = get_data_gateway()

    from processing import get_ticker_event_summary

    summary = get_ticker_event_summary(gateway, ticker, as_of_date=as_of_date)
    if summary.event_score is None:
        # Price history couldn't be loaded today. Treating that as 0.0 would hide a real
        # spike (or, against a 0.0 baseline, invent one), so skip and try again next run.
        result["status"] = "skipped_event_data_unavailable"
        result["error"] = getattr(summary, "error", None)
        return result
    event_score = float(summary.event_score)
    result["event_score"] = event_score
    result["dominant_events"] = list(summary.dominant_events or [])
    result["baseline_score"] = baseline_score
    result["delta"] = round(event_score - baseline_score, 4)

    fire, reason = should_rerun(event_score, baseline_score)
    if not fire:
        result["status"] = f"skipped_{reason}"
        return result

    if not allow_rerun:
        result["status"] = "would_rerun"
        return result

    analysis_run_id, existing = _start_rerun(
        db,
        ticker,
        creator_id=token_service.get_system_user_id(db),
        analysis_date=as_of_date,
        analysis_service=analysis_service,
    )
    if existing:
        result["status"] = "skipped_already_running"
        return result

    result["status"] = "rerun_started"
    result["analysis_run_id"] = analysis_run_id
    logger.info(
        "Event monitor re-analysis started ticker=%s event_score=%.2f baseline=%.2f events=%s run_id=%s",
        ticker,
        event_score,
        baseline_score,
        result["dominant_events"],
        analysis_run_id,
    )
    return result


def run_event_monitor(
    db: Session,
    *,
    limit: int = MAX_TICKERS_PER_RUN,
    allow_rerun: bool = True,
    gateway: Any = None,
    analysis_service: Any = None,
    as_of_date: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Check the monitored universe and return a summary suitable for one log line."""
    now = now or datetime.utcnow()
    tickers = select_monitor_universe(db, limit=limit, now=now)
    statuses: Dict[str, int] = {}
    reruns: List[str] = []
    errors: List[str] = []

    for ticker in tickers:
        # Stamped up front and whatever the outcome: a ticker that errors or is skipped has
        # still used its place, and must yield to the ones behind it next run.
        try:
            record_checked(db, ticker, now)
        except Exception:
            logger.exception("Event monitor could not record check ticker=%s", ticker)
            db.rollback()
        try:
            outcome = check_ticker(
                db,
                ticker,
                allow_rerun=allow_rerun,
                gateway=gateway,
                analysis_service=analysis_service,
                as_of_date=as_of_date,
                now=now,
            )
        except Exception:
            # One unreachable vendor or bad symbol must not abandon the rest of the run.
            logger.exception("Event monitor check failed ticker=%s", ticker)
            db.rollback()
            errors.append(ticker)
            statuses["error"] = statuses.get("error", 0) + 1
            continue
        status = outcome.get("status", "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        if status == "rerun_started":
            reruns.append(ticker)

    return {
        "checked": len(tickers),
        "statuses": statuses,
        "reruns": reruns,
        "errors": errors,
    }
