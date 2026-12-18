"""Digest service: generation helpers and history for user briefs."""

import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import exists, text
from sqlalchemy.orm import Session

from ai_engine.tradingagents.agents.utils.trace_utils import sort_agent_steps
from models.db_models import Execution, Report
from services import token_service
from services.cost_facts import parse_metadata
from services.subscription_service import subscriptions_for_user
from utils.time_utils import as_utc, utc_iso


logger = logging.getLogger(__name__)


class InsufficientDigestBalance(RuntimeError):
    """The user cannot pay for the brief, so nothing was charged or run.

    The router used to map every RuntimeError to 402 "Purchase Tokens", so an
    unrelated crash inside the digest told users to buy tokens. This type lets
    the router send 402 only when the balance check really failed. It still
    subclasses RuntimeError so older callers that catch RuntimeError keep working.
    """


class BriefInProgress(RuntimeError):
    """A brief for this user and slot is already being made; nothing was charged.

    Two tabs, an API retry, or a click while the scheduled brief was running
    each paid 20 tokens, ran the pipeline and emailed again, because the charge
    only checked the balance.
    """


# Seconds a client should wait before asking again after BriefInProgress.
BRIEF_IN_PROGRESS_RETRY_AFTER_SECONDS = 60

# A "running" digest Execution older than this is treated as stuck (crashed
# process; cleanup_stuck_executions.py only runs by hand), not as in progress,
# so a dead run cannot block the user's slot for the rest of the day.
_RUNNING_BRIEF_MAX_AGE = timedelta(minutes=30)

# The backend is a single process, so an in-process set is enough to stop two
# requests (or a request and the scheduler) from both charging for one slot.
_claims_lock = threading.Lock()
_claimed_slots: set[tuple[int, str]] = set()


def _user_brief_filters(user_id: int) -> tuple:
    """Filters that pick this user's brief runs (daily and weekly alike)."""
    return (
        Execution.execution_type == "daily_digest",
        Execution.subject_type == "user_date",
        Execution.creator_id == user_id,
    )


def _try_claim_slot(user_id: int, slot: str) -> bool:
    with _claims_lock:
        key = (user_id, slot)
        if key in _claimed_slots:
            return False
        _claimed_slots.add(key)
        return True


def _release_slot(user_id: int, slot: str) -> None:
    with _claims_lock:
        _claimed_slots.discard((user_id, slot))


def _running_brief_exists(db: Session, user_id: int, subject_id: str) -> bool:
    """A recent digest run for this slot that has not finished yet.

    Catches runs the in-process claim cannot see, e.g. one started before a
    restart that is still marked running.
    """
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - _RUNNING_BRIEF_MAX_AGE
    return (
        db.query(Execution.id)
        .filter(
            *_user_brief_filters(user_id),
            Execution.subject_id == subject_id,
            Execution.status == "running",
            Execution.created_at >= cutoff,
        )
        .first()
        is not None
    )


class DigestBriefItem:
    """One brief item (mirrors router DigestBriefItem shape)."""

    def __init__(
        self,
        execution_id: int,
        created_at: str,
        narrative: str,
        what_to_watch: str,
        digest_date: str,
        span_type: str = "daily",
        span_label: str = "Daily",
        priority_tickers: Optional[List[str]] = None,
        important_events: Optional[list[dict]] = None,
        user_note: Optional[str] = None,
        narrative_style: Optional[str] = None,
        user_focus_tickers: Optional[List[str]] = None,
        references: Optional[list] = None,
        resources: Optional[list] = None,
        agent_steps: Optional[list] = None,
        raw_metadata: Optional[dict] = None,
    ):
        self.execution_id = execution_id
        self.created_at = created_at
        self.narrative = narrative
        self.what_to_watch = what_to_watch
        self.digest_date = digest_date
        self.span_type = span_type
        self.span_label = span_label
        self.priority_tickers = priority_tickers or []
        self.important_events = important_events or []
        self.user_note = user_note
        self.narrative_style = narrative_style
        self.user_focus_tickers = user_focus_tickers
        self.references = references
        self.resources = resources
        self.agent_steps = agent_steps
        self.raw_metadata = raw_metadata


def _get_zone(timezone_name: Optional[str]) -> Optional[ZoneInfo]:
    """Return a validated ZoneInfo or None when the timezone is absent/invalid."""
    if not timezone_name:
        return None
    try:
        return ZoneInfo(timezone_name)
    except Exception:
        return None


def _local_day_for_execution(subject_id: str, created_at: Optional[datetime], timezone_name: Optional[str]) -> Optional[str]:
    """Map a stored daily brief execution to the user's local day when possible."""
    parts = str(subject_id).split(":", 2)
    if len(parts) < 2:
        return None
    slot = parts[1] if len(parts) == 2 else f"{parts[1]}:{parts[2]}"
    if slot.startswith("w:"):
        return slot

    ts = as_utc(created_at)
    tz = _get_zone(timezone_name)
    if ts is not None and tz is not None:
        return ts.astimezone(tz).date().isoformat()
    return slot


class DateOutOfRangeError(ValueError):
    """The local day cannot be turned into UTC bounds within datetime's range."""


def _utc_bounds_for_local_day(slot: str, timezone_name: Optional[str]) -> Optional[tuple[datetime, datetime]]:
    """Return naive UTC DB bounds for a local calendar day."""
    tz = _get_zone(timezone_name)
    if tz is None:
        return None

    local_start = datetime.strptime(slot, "%Y-%m-%d").replace(tzinfo=tz)
    # 9999-12-31 has no next day, and 0001-01-01 midnight east of UTC falls
    # before year 1 in UTC; datetime raises OverflowError for both.
    try:
        local_end = local_start + timedelta(days=1)
        start_utc = local_start.astimezone(timezone.utc).replace(tzinfo=None)
        end_utc = local_end.astimezone(timezone.utc).replace(tzinfo=None)
    except (OverflowError, ValueError) as e:
        raise DateOutOfRangeError(slot) from e
    return start_utc, end_utc


_SPAN_TYPES = ("daily", "weekly")


def _check_span(span_type: str) -> None:
    # Refuse rather than guess: these two helpers used to disagree on unknown
    # values (slot fell through to weekly, run fell through to daily), so
    # 'monthly' was billed as weekly but produced a daily brief.
    if span_type not in _SPAN_TYPES:
        raise ValueError(f"Unknown span type {span_type!r}; expected 'daily' or 'weekly'")


def _build_slot(span_type: str, digest_date: str) -> str:
    """Return slot key used in subject_id."""
    _check_span(span_type)
    return digest_date if span_type == "daily" else f"w:{digest_date}"


def load_platform_reports_for_ticker(ticker: str) -> Tuple[dict, Optional[str]]:
    """Latest platform reports and share URL for a ticker, for the brief's context.

    Lives here, not in ai_engine/briefing_agent, because ai_engine may not import
    backend services: the reports sit in the backend database and the share URL is
    signed with the backend secret. The brief runs in this process, so passing this
    function in is simpler than an HTTP round trip to ourselves.
    """
    from services.report_service import ReportService
    from services.share_service import get_share_url

    report_svc = ReportService()
    latest = report_svc.get_latest_execution_for_ticker(ticker)
    if not latest:
        return {}, None
    execution_id, _ = latest
    reports = report_svc.get_reports_with_scores(execution_id, execution_type="ticker")
    return reports, get_share_url(execution_id)


def load_portfolio_tickers(user_id: int, db: Session) -> List[str]:
    """The user's subscribed tickers for the brief (upper-case, by ticker).

    Lives here rather than in ai_engine because Subscription is a backend model; ai_engine
    gets this function passed in (backend -> ai_engine only).
    """
    return [s.ticker.upper() for s in subscriptions_for_user(user_id, db)]


def load_recent_digest_rows(user_id: int, db: Session, limit: int):
    """The user's stored daily-digest (Execution, Report) rows, newest first.

    The brief turns these into its "recent briefs" context. The query moved here from
    ai_engine so ai_engine no longer imports models.db_models.
    """
    return (
        db.query(Execution, Report)
        .join(Report, Report.execution_id == Execution.id)
        .filter(
            *_user_brief_filters(user_id),
            Report.report_type == "daily_digest",
        )
        .order_by(Execution.created_at.desc(), Report.created_at.desc(), Execution.id.desc())
        .limit(limit)
        .all()
    )


def run_digest_for_user(user_id: int, digest_date: str, db: Session, **kwargs):
    """ai_engine.briefing_agent.run_digest with the backend's data passed in.

    The API, the scheduler and run_briefing_standalone.py all need the same fetcher
    and loaders; the standalone script used to wire them up by hand. Imports stay lazy
    so tests can patch briefing_agent.run_digest and info_fetcher.get_info_fetcher.
    """
    from ai_engine.briefing_agent import run_digest
    from services.info_fetcher import get_info_fetcher

    kwargs.setdefault("fetcher", get_info_fetcher())
    kwargs.setdefault("platform_reports_loader", load_platform_reports_for_ticker)
    kwargs.setdefault("portfolio_tickers_loader", load_portfolio_tickers)
    kwargs.setdefault("recent_digests_loader", load_recent_digest_rows)
    return run_digest(user_id=user_id, digest_date=digest_date, db=db, **kwargs)


def build_digest_metadata(
    result,
    *,
    digest_date: str,
    span_type: str,
    user_note: Optional[str] = None,
    narrative_style: Optional[str] = None,
    user_focus_tickers: Optional[list[str]] = None,
) -> dict:
    """Report metadata for a brief, in the shape BriefPage and the history reader expect.

    Shared so the standalone script cannot drift again: its own copy lacked
    important_events, span_type/span_label, focus_snapshot and the token-usage keys.
    """
    metadata: dict = {
        "digest_date": getattr(result, "digest_date", digest_date),
        "span_type": getattr(result, "span_type", span_type),
        "span_label": getattr(result, "span_label", "Daily"),
        "priority_tickers": getattr(result, "priority_tickers", []),
        "important_events": [
            event.model_dump() if hasattr(event, "model_dump") else event
            for event in (getattr(result, "important_events", None) or [])
        ],
        "what_to_watch": getattr(result, "what_to_watch", ""),
    }
    # Optional per-ticker snapshot for UI: price + span-aware percent change.
    focus_snapshot = getattr(result, "focus_snapshot", None)
    if isinstance(focus_snapshot, dict) and focus_snapshot:
        metadata["focus_snapshot"] = focus_snapshot
    if user_note:
        metadata["user_note"] = user_note
    if narrative_style:
        metadata["narrative_style"] = narrative_style
    if user_focus_tickers:
        metadata["user_focus_tickers"] = user_focus_tickers
    if getattr(result, "references", None):
        metadata["references"] = [
            r.model_dump() if hasattr(r, "model_dump") else r
            for r in (result.references or [])
        ]
    if getattr(result, "resources", None):
        metadata["resources"] = list(result.resources or [])
    if getattr(result, "agent_steps", None):
        metadata["agent_steps"] = list(result.agent_steps or [])
    # Optional LLM usage metadata
    for key in (
        "input_tokens", "output_tokens", "total_tokens", "cost_usd", "known_cost_usd",
        "unknown_cost_calls", "per_call", "models_used",
    ):
        value = getattr(result, key, None)
        if value is not None:
            metadata[key] = value
    # A None cost next to measured tokens means a model had no price. It must be stored
    # as None: with the key left out, cost_facts reads the brief as a legacy, known $0.
    if "cost_usd" not in metadata and (
        metadata.get("total_tokens") is not None or metadata.get("unknown_cost_calls")
    ):
        metadata["cost_usd"] = None
    return metadata


def persist_digest(execution_id: int, result, metadata: dict) -> None:
    """Save the brief's Report and mark its Execution completed.

    Both steps are required: _completed_brief_filters only shows "completed" runs,
    so a saved report on a run left "running" never appears in BriefPage history.
    """
    from services.report_service import save_report, update_execution_status

    save_report(
        execution_id,
        "daily_digest",
        content=getattr(result, "narrative", ""),
        metadata=metadata,
    )
    update_execution_status(execution_id, "completed")


def _fail_and_refund(execution_id: int, user_id: int, db: Session, error: BaseException) -> None:
    """Mark the brief's Execution failed and give the tokens back.

    Each step is best-effort: a failure here must not hide the original error.
    """
    if isinstance(error, asyncio.CancelledError):
        logger.warning("Digest cancelled for user_id=%s execution_id=%s", user_id, execution_id)
    else:
        logger.error(
            "Digest generation failed for user_id=%s execution_id=%s",
            user_id, execution_id, exc_info=error,
        )
    from services.report_service import update_execution_status
    try:
        update_execution_status(
            execution_id, "failed", error_message=f"{type(error).__name__}: {error}"
        )
    except Exception as update_err:
        logger.error("Failed to update execution status after error: %s", update_err)

    try:
        from services.token_service import refund_for_failed_digest
        if refund_for_failed_digest(execution_id, db):
            logger.info("Refunded tokens for failed digest: execution_id=%s user_id=%s", execution_id, user_id)
        else:
            logger.warning("Failed to refund tokens for failed digest: execution_id=%s user_id=%s", execution_id, user_id)
    except Exception as refund_err:
        logger.error("Error during automatic refund for failed digest: %s", refund_err)


async def run_and_store_digest(
    db: Session,
    user_id: int,
    *,
    digest_date: str,
    span_type: str,
    max_priority_tickers: int = 5,
    user_note: Optional[str] = None,
    narrative_style: Optional[str] = None,
    user_focus_tickers: Optional[list[str]] = None,
) -> Tuple["DigestResultProtocol", dict, int, str]:
    """
    Shared helper used by both the HTTP API and the scheduler.

    - Raises BriefInProgress, without charging, when a brief for this user and
      slot is already being made (by this process or a recent running run).
    - Deducts tokens and creates an Execution.
    - Runs the digest workflow.
    - Persists the Report with metadata.
    - Returns (result, metadata, execution_id, slot).
    """
    slot = _build_slot(span_type, digest_date)
    subject_id = f"{user_id}:{slot}"
    if not _try_claim_slot(user_id, slot):
        raise BriefInProgress("Your brief for this day is still being made. Try again in a minute.")
    try:
        try:
            running = _running_brief_exists(db, user_id, subject_id)
        except Exception as e:
            # The in-process claim above still guards this process.
            logger.warning("Running-brief lookup failed for user_id=%s slot=%s: %s", user_id, slot, e)
            running = False
        if running:
            raise BriefInProgress("Your brief for this day is still being made. Try again in a minute.")
        return await _run_and_store_digest_claimed(
            db,
            user_id,
            digest_date=digest_date,
            span_type=span_type,
            max_priority_tickers=max_priority_tickers,
            user_note=user_note,
            narrative_style=narrative_style,
            user_focus_tickers=user_focus_tickers,
            slot=slot,
            subject_id=subject_id,
        )
    finally:
        _release_slot(user_id, slot)


async def _run_and_store_digest_claimed(
    db: Session,
    user_id: int,
    *,
    digest_date: str,
    span_type: str,
    max_priority_tickers: int,
    user_note: Optional[str],
    narrative_style: Optional[str],
    user_focus_tickers: Optional[list[str]],
    slot: str,
    subject_id: str,
) -> Tuple["DigestResultProtocol", dict, int, str]:
    """run_and_store_digest's work once the caller holds the slot claim."""
    # Import before charging: a broken ai_engine should fail without taking tokens.
    try:
        from ai_engine.briefing_agent import run_digest  # noqa: F401  imported lazily
        from services.info_fetcher import get_info_fetcher  # noqa: F401
    except ImportError:
        logger.exception("Digest import failed while loading ai_engine.briefing_agent")
        raise

    deduct_ok, execution_id = token_service.deduct_for_digest(user_id, subject_id, db)
    if not deduct_ok or execution_id is None:
        raise InsufficientDigestBalance(
            "Insufficient token balance for User Daily Brief. Please Purchase Tokens."
        )

    # Everything after the charge sits under one handler. It used to cover only
    # run_digest, so when save_report raised ("database is locked") the user was
    # charged, nothing was saved and the Execution stayed "running" until the
    # manual cleanup script ran. CancelledError is listed on its own because a
    # client disconnect arrives as asyncio.CancelledError, which `except
    # Exception` skips; it is re-raised after cleanup. The refund is idempotent, so one call here is safe.
    try:
        result = await asyncio.to_thread(
            run_digest_for_user,
            user_id=user_id,
            digest_date=digest_date,
            db=db,
            config=None,
            max_priority_tickers=max_priority_tickers,
            user_note=user_note,
            narrative_style=narrative_style,
            user_focus_tickers=user_focus_tickers,
            span_type=span_type,
        )
        metadata = build_digest_metadata(
            result,
            digest_date=digest_date,
            span_type=span_type,
            user_note=user_note,
            narrative_style=narrative_style,
            user_focus_tickers=user_focus_tickers,
        )
    except (Exception, asyncio.CancelledError) as e:
        _fail_and_refund(execution_id, user_id, db, e)
        raise

    # persist_digest opens its own sessions (save_report, update_execution_status),
    # so it can run in a thread. A "database is locked" retry would otherwise
    # stall every other request in this single backend process.
    persist_future = asyncio.ensure_future(
        asyncio.to_thread(persist_digest, execution_id, result, metadata)
    )
    try:
        await asyncio.shield(persist_future)
    except asyncio.CancelledError as cancel:
        # The thread cannot be stopped. Wait for it so its final status write does
        # not land after ours: marking the run failed and then having the thread
        # mark it completed would hand the user a refunded brief. While this was
        # a plain call a cancel could not arrive mid-save, so a saved brief kept
        # its charge; that stays true here.
        while not persist_future.done():
            try:
                await asyncio.shield(persist_future)
            except asyncio.CancelledError:
                pass
            except Exception:
                break
        persist_error = persist_future.exception()
        if persist_error is not None:
            _fail_and_refund(execution_id, user_id, db, persist_error)
        raise cancel
    except Exception as e:
        _fail_and_refund(execution_id, user_id, db, e)
        raise

    # Update Usage entry with actual LLM usage from report metadata
    try:
        from services.cost_facts import unknown_call_count
        from services.token_service import update_usage_with_llm_data

        llm_tokens = metadata.get("total_tokens")
        if llm_tokens and llm_tokens > 0:
            # A brief with tokens but a None cost had at least one unpriced call even
            # when the agent gave no count. build_digest_metadata always sets the
            # cost_usd key when tokens are present, so cost_unknown sees the None.
            unknown_calls = unknown_call_count(metadata)
            update_usage_with_llm_data(
                execution_id=execution_id,
                db=db,
                llm_tokens=llm_tokens,
                input_tokens=metadata.get("input_tokens"),
                output_tokens=metadata.get("output_tokens"),
                cost_usd=metadata.get("cost_usd"),
                known_cost_usd=metadata.get("known_cost_usd"),
                unknown_cost_calls=unknown_calls,
                models_used=metadata.get("models_used"),
            )
            logger.info(
                # %s, not %.4f: cost_usd is None when a model has no price.
                "Updated Usage entry with LLM data: execution_id=%s tokens=%s cost_usd=%s",
                execution_id, llm_tokens, metadata.get("cost_usd")
            )
    except Exception as e:
        logger.warning("Failed to update Usage entry with LLM data: %s", e)

    # No email here: the route sends through email_new_brief and the scheduler
    # through send_daily_digest_email_to_user, so a send here would go out twice.
    return result, metadata, execution_id, slot


async def email_new_brief(execution_id: Optional[int], user_id: int, user_email: Optional[str]) -> Optional[str]:
    """Email a just-made brief to `user_email`; return the delivery outcome.

    Returns None when no send was attempted (no run id or no address),
    otherwise SENT, UNKNOWN, FAILED or NOT_CONFIGURED. This used to throw the
    result away and always log "Brief email sent", even when SMTP failed or no
    mail service was set up. The send never fails the brief: a crash in the
    sender counts as FAILED.
    """
    if not execution_id or not user_email:
        return None
    from services import email_service

    try:
        # A blocking SMTP send (30 s timeout, then a 15 s API fallback) used to
        # run on the event loop and freeze every request in the process. The
        # function opens its own SessionLocal, so the thread never touches `db`.
        outcome = await asyncio.to_thread(
            email_service.deliver_daily_digest_email_to_user, execution_id, user_email
        )
    except Exception as e:
        logger.warning(
            "Brief email failed for user_id=%s execution_id=%s: %s", user_id, execution_id, e
        )
        return email_service.FAILED

    if outcome == email_service.SENT:
        logger.info("Brief email sent to user_id=%s execution_id=%s", user_id, execution_id)
        return outcome
    if outcome not in (email_service.UNKNOWN, email_service.FAILED, email_service.NOT_CONFIGURED):
        # NO_BRIEF (the run was just saved, so this means a lost report) or an
        # unexpected value: nothing reached the user.
        outcome = email_service.FAILED
    logger.warning(
        "Brief email not confirmed for user_id=%s execution_id=%s: %s", user_id, execution_id, outcome
    )
    return outcome


def _completed_brief_filters(user_id: int) -> tuple:
    """Filters for a daily_digest run that finished and has a saved brief.

    History dates and the per-day list must use the same rule. The dates
    endpoint used to count every run, including failed and still-running ones
    with no report, so BriefPage could auto-open a newest day that had no
    brief and show counts higher than the briefs it could load.
    """
    has_report = exists().where(
        Report.execution_id == Execution.id,
        Report.report_type == "daily_digest",
    )
    return (
        *_user_brief_filters(user_id),
        Execution.status == "completed",
        has_report,
    )


def get_digest_dates(
    db: Session, user_id: int, days: int, timezone_name: Optional[str] = None
) -> tuple[List[str], dict[str, int]]:
    """
    Return (dates, count_by_date) for the user's digest history in the last `days`.
    dates = list of slot keys (YYYY-MM-DD or w:YYYY-MM-DD) ordered by oldest first,
    so the last slot is the one with the most recent brief (daily or weekly, whichever is later).
    """
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days - 1)
    rows = (
        db.query(Execution.subject_id, Execution.created_at)
        .filter(
            *_completed_brief_filters(user_id),
            Execution.created_at >= since,
        )
        .all()
    )
    count_by_date: dict[str, int] = {}
    latest_created_by_slot: dict[str, datetime] = {}
    for subject_id, created_at in rows:
        if not subject_id:
            continue
        date_str = _local_day_for_execution(str(subject_id), created_at, timezone_name)
        if date_str:
            count_by_date[date_str] = count_by_date.get(date_str, 0) + 1
            # Keep the latest created_at for this slot (for ordering)
            ts = as_utc(created_at)
            if ts:
                prev = latest_created_by_slot.get(date_str)
                if prev is None or ts > prev:
                    latest_created_by_slot[date_str] = ts
    # Order slots by latest brief time ascending so the last element is the most recent
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    dates = sorted(
        count_by_date.keys(),
        key=lambda s: (latest_created_by_slot.get(s) or epoch),
    )
    return dates, count_by_date


def _report_to_brief_item(ex: Execution, report: Report, slot: str) -> DigestBriefItem:
    meta: dict = parse_metadata(report.metadata_json)
    narrative = report.content or ""
    what_to_watch = str(meta.get("what_to_watch") or "")
    digest_date = str(meta.get("digest_date") or slot)
    span_type = str(meta.get("span_type") or "daily")
    span_label = str(meta.get("span_label") or "Daily")
    priority_tickers = meta.get("priority_tickers") or []
    if not isinstance(priority_tickers, list):
        priority_tickers = []
    important_events = meta.get("important_events") or []
    if not isinstance(important_events, list):
        important_events = []
    user_note = meta.get("user_note")
    narrative_style = meta.get("narrative_style")
    user_focus_tickers = meta.get("user_focus_tickers") or None
    if user_focus_tickers is not None and not isinstance(user_focus_tickers, list):
        user_focus_tickers = None
    refs = meta.get("references")
    if refs is not None and not isinstance(refs, list):
        refs = None
    resources = meta.get("resources")
    if resources is not None and not isinstance(resources, list):
        resources = None
    agent_steps = meta.get("agent_steps")
    if agent_steps is not None and not isinstance(agent_steps, list):
        agent_steps = None
    elif isinstance(agent_steps, list):
        agent_steps = sort_agent_steps(agent_steps)
    created_at = utc_iso(ex.created_at) or ""
    return DigestBriefItem(
        execution_id=ex.id,
        created_at=created_at,
        narrative=narrative,
        what_to_watch=what_to_watch,
        digest_date=digest_date,
        span_type=span_type,
        span_label=span_label,
        priority_tickers=[str(t) for t in priority_tickers],
        important_events=[event for event in important_events if isinstance(event, dict)],
        user_note=str(user_note) if user_note is not None else None,
        narrative_style=str(narrative_style) if narrative_style is not None else None,
        user_focus_tickers=[str(t) for t in (user_focus_tickers or [])] or None,
        references=refs,
        resources=resources,
        agent_steps=agent_steps,
        raw_metadata=meta or None,
    )


def get_digests_for_date(
    db: Session, user_id: int, slot: str, timezone_name: Optional[str] = None
) -> List[DigestBriefItem]:
    """
    Return all stored briefs for the given slot for the user, newest first.
    slot: YYYY-MM-DD (daily) or w:YYYY-MM-DD (weekly).
    """
    query = (
        db.query(Execution)
        .filter(*_completed_brief_filters(user_id))
        .order_by(Execution.created_at.desc())
    )

    if slot.startswith("w:"):
        subject_id = f"{user_id}:{slot}"
        executions = query.filter(Execution.subject_id == subject_id).all()
    else:
        bounds = _utc_bounds_for_local_day(slot, timezone_name)
        if bounds is not None:
            start_utc, end_utc = bounds
            executions = (
                query
                .filter(
                    Execution.created_at >= start_utc,
                    Execution.created_at < end_utc,
                    ~Execution.subject_id.like(f"{user_id}:w:%"),
                )
                .all()
            )
        else:
            subject_id = f"{user_id}:{slot}"
            executions = query.filter(Execution.subject_id == subject_id).all()

    briefs: List[DigestBriefItem] = []
    for ex in executions:
        report = (
            db.query(Report)
            .filter(
                Report.execution_id == ex.id,
                Report.report_type == "daily_digest",
            )
            .first()
        )
        if report:
            briefs.append(_report_to_brief_item(ex, report, slot))
    return briefs


def _brief_options(user_note, narrative_style, user_focus_tickers) -> tuple:
    """The request options a stored brief must share to be handed back again.

    build_digest_metadata only stores these keys when they are truthy, so an
    empty note or focus list and a missing one must compare equal.
    """
    return (
        user_note or None,
        narrative_style or None,
        tuple(str(t) for t in (user_focus_tickers or [])) or None,
    )


def find_reusable_brief(
    db: Session,
    user_id: int,
    *,
    digest_date: str,
    span_type: str,
    user_note: Optional[str] = None,
    narrative_style: Optional[str] = None,
    user_focus_tickers: Optional[list[str]] = None,
) -> Optional[DigestBriefItem]:
    """Newest finished brief in this slot made with the same options, or None.

    GET /api/digest used to charge 20 tokens on every call, so re-opening the
    Brief page or a client/proxy retry paid again for the same brief. Only
    completed runs with a saved report count (same rule as history), so a
    failed or still-running run is never handed back. max_priority_tickers is
    not stored in the brief's metadata, so it cannot take part in the match.
    """
    slot = _build_slot(span_type, digest_date)
    wanted = _brief_options(user_note, narrative_style, user_focus_tickers)
    executions = (
        db.query(Execution)
        .filter(
            *_completed_brief_filters(user_id),
            Execution.subject_id == f"{user_id}:{slot}",
        )
        .order_by(Execution.created_at.desc(), Execution.id.desc())
        .all()
    )
    for ex in executions:
        report = (
            db.query(Report)
            .filter(Report.execution_id == ex.id, Report.report_type == "daily_digest")
            .first()
        )
        if report is None:
            continue
        item = _report_to_brief_item(ex, report, slot)
        if _brief_options(item.user_note, item.narrative_style, item.user_focus_tickers) == wanted:
            return item
    return None


class BriefStillRunning(Exception):
    """The brief is still being made, so deleting it now would lose its refund."""


def delete_brief(db: Session, user_id: int, execution_id: int) -> bool:
    """
    Delete a daily_digest brief (Execution and its Reports; Reports cascade).
    Returns True if deleted, False if not found or not owned by user.
    Raises BriefStillRunning if the brief has not finished yet.
    """
    # Every refund path (token_service._refund_failed_execution and the
    # execution_recovery sweep) needs this row. Deleting a running brief, or a
    # failed one whose refund isn't written yet, loses the user's tokens for
    # good, so lock the row (as admin_actions.delete_analysis does) and only
    # delete a finished brief whose refund is settled.
    db.execute(text("UPDATE executions SET id=id WHERE id=:id"), {"id": execution_id})
    ex = (
        db.query(Execution)
        .filter(
            Execution.id == execution_id,
            *_user_brief_filters(user_id),
        )
        .populate_existing()
        .first()
    )
    if not ex:
        db.rollback()
        return False
    if ex.status not in ("completed", "failed"):
        db.rollback()
        raise BriefStillRunning()
    if ex.status == "failed":
        # Does nothing if the refund already exists. It commits, which ends
        # the lock, but "failed" is final so the row can't change under us.
        token_service.refund_for_failed_digest(execution_id, db)
    db.delete(ex)
    db.commit()
    return True
