"""User Daily Brief API: generate and retrieve tailored daily market briefs for the current user."""

import logging
import time
from datetime import date as date_cls, datetime, timedelta, timezone
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from backend.processing import ImportantEvent

from auth import get_current_user
from api_docs import (
    DIGEST_GET_RESPONSES,
    DIGEST_TODAY_ONLY_DETAIL,
    SEND_EMAIL_RATE_LIMIT_MAX,
    SEND_EMAIL_RATE_LIMIT_WINDOW_SECONDS,
    SEND_EMAIL_RATE_LIMITED_MESSAGE,
)
from routers._dates import is_strict_iso_date
from routers.schedule import MAX_FOCUS_TICKERS, normalize_focus_tickers
from database import get_db
from services.digest_service import (
    BRIEF_IN_PROGRESS_RETRY_AFTER_SECONDS,
    BriefInProgress,
    DateOutOfRangeError,
    InsufficientDigestBalance,
    email_new_brief,
    find_reusable_brief,
    run_and_store_digest,
    BriefStillRunning,
    delete_brief as svc_delete_brief,
    get_digest_dates as svc_get_digest_dates,
    get_digests_for_date as svc_get_digests_for_date,
)
from services.report_service import save_report
from services.schedule_service import validate_timezone_name
from services.share_service import get_share_url
from services.email_service import (
    FAILED,
    NO_BRIEF,
    NOT_CONFIGURED,
    SENT,
    UNKNOWN,
    deliver_daily_digest_email_to_user,
)
from services.rate_window import SlotLimit
from models.db_models import Execution

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Digests"])


class DigestResponse(BaseModel):
    execution_id: Optional[int] = None
    narrative: str
    what_to_watch: str
    digest_date: str
    priority_tickers: list[str]
    important_events: list[ImportantEvent] = Field(default_factory=list)
    span_type: str = "daily"
    span_label: str = "Daily"
    references: Optional[list[dict]] = None
    resources: Optional[list[dict]] = None
    agent_steps: Optional[list[dict]] = None
    user_note: Optional[str] = None
    narrative_style: Optional[str] = None
    user_focus_tickers: Optional[list[str]] = None
    raw_metadata: Optional[dict] = None
    share_url: Optional[str] = None
    focus_snapshot: Optional[dict[str, dict]] = None
    # True when an earlier stored brief was handed back without a charge.
    reused: bool = False
    # When the returned brief was made (ISO, UTC). Set for reused briefs.
    created_at: Optional[str] = None
    # What happened to the email of a newly made brief. Null for a reused
    # brief or when no send was tried (no address on the account). "sent" or
    # "unknown" means it may be in the inbox already, so clients should not
    # offer "Email this brief" again straight away.
    emailed: Optional[Literal["sent", "unknown", "failed", "not_configured"]] = None


class DigestDatesResponse(BaseModel):
    dates: list[str]
    count_by_date: dict[str, int]  # date (YYYY-MM-DD) -> number of briefs that day


class DigestBriefItem(BaseModel):
    execution_id: int
    created_at: str  # ISO format
    narrative: str
    what_to_watch: str
    digest_date: str
    span_type: str = "daily"
    span_label: str = "Daily"
    priority_tickers: list[str]
    important_events: list[ImportantEvent] = Field(default_factory=list)
    user_note: Optional[str] = None
    narrative_style: Optional[str] = None
    user_focus_tickers: Optional[list[str]] = None
    references: Optional[list[dict]] = None
    resources: Optional[list[dict]] = None
    agent_steps: Optional[list[dict]] = None
    raw_metadata: Optional[dict] = None
    share_url: Optional[str] = None
    focus_snapshot: Optional[dict[str, dict]] = None


class DigestListForDateResponse(BaseModel):
    date: str
    briefs: list[DigestBriefItem]


def _today_for_timezone(timezone_name: Optional[str]) -> str:
    """Return today's date in the user's timezone, or UTC when none is given.

    The name must already have passed validate_timezone_name. A silent UTC
    fallback here used to bill 20 tokens for a brief of the wrong day when the
    client sent a typo like "Asia/Jerusalm".
    """
    if timezone_name:
        return datetime.now(ZoneInfo(timezone_name)).date().isoformat()
    return datetime.now(timezone.utc).date().isoformat()


def _is_today_or_adjacent(day: str, today: str) -> bool:
    """True when day is today or one day either side of it.

    The day of slack covers a browser whose clock or zone data is a little off
    the server's around midnight, so it can still ask for "its" today.
    """
    gap = date_cls.fromisoformat(day) - date_cls.fromisoformat(today)
    return abs(gap) <= timedelta(days=1)


@router.get("/digest", response_model=DigestResponse, responses=DIGEST_GET_RESPONSES)
async def get_digest(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    date: Optional[str] = Query(
        None,
        description=(
            "Date for the digest (YYYY-MM-DD). Default: today in the request's timezone. "
            "Only today (one day either side allowed for clock differences) is accepted; "
            "other dates get 400. Read older briefs from /api/digest/history. "
            "For weekly, the end date."
        ),
    ),
    # Literal so FastAPI answers 422 before any tokens are charged. A free str
    # let 'monthly' / 'Daily' / 'custom' be billed and stored in the weekly slot
    # while the agent ran a daily brief.
    span: Literal["daily", "weekly"] = Query(
        "daily",
        description="Time span: 'daily' (single day) or 'weekly' (7 days ending on date).",
    ),
    max_priority_tickers: int = Query(5, ge=1, le=20, description="Max tickers to analyze in depth"),
    user_note: Optional[str] = Query(
        None,
        max_length=2000,
        description="Optional free-form note from the user to be considered by the digest writer.",
    ),
    narrative_style: Optional[str] = Query(
        None,
        max_length=64,
        description=(
            "Optional style preference for the brief narrative, e.g. "
            "'concise', 'professional', 'technical', 'story-like'."
        ),
    ),
    user_focus_tickers: Optional[list[str]] = Query(
        None,
        description=(
            "Optional explicit list of portfolio tickers the brief should focus on. "
            "If provided, this strongly guides focus selection. "
            f"At most {MAX_FOCUS_TICKERS} valid symbols."
        ),
    ),
    timezone_name: Optional[str] = Query(
        None,
        alias="timezone",
        max_length=64,
        description="Optional IANA timezone name from the client, e.g. 'Asia/Jerusalem'.",
    ),
    fresh: bool = Query(
        False,
        description=(
            "Make and charge a new brief even when one with the same options already "
            "exists for this date and span. Default false: the existing brief is returned free."
        ),
    ),
):
    """
    Get or generate the User Daily Brief for the current user's portfolio.

    If a finished brief already exists for the same date and span with the same
    user_note, narrative_style and user_focus_tickers, it is returned free with
    "reused": true and its created_at. Otherwise, or with fresh=true, a new brief
    is generated, stored and charged (20 tokens).

    If a brief for the same date and span is still being made (another request
    or the scheduled run), the answer is 409 with a Retry-After header and
    nothing is charged, also with fresh=true.

    A new brief uses the user's subscribed tickers, ranks them by attention (moves,
    news), fetches evidence and platform reports, then runs interpretation agents to
    produce a narrative brief and a "what to watch" section. Use span=daily (default)
    or span=weekly.

    A newly made brief is also emailed to the account's address before the
    response is sent, so the response can wait for the mail server (up to about
    45 seconds when SMTP is slow). "emailed" says what happened: "sent",
    "unknown" (may have arrived; do not resend straight away), "failed" or
    "not_configured". It is null for a reused brief or when no email was tried.
    """
    if date is not None:
        # Check before run_and_store_digest charges tokens. The agent used to be
        # the first to reject e.g. 2026-13-45 or 11/16/2026, after the charge,
        # leaving a failed run under an impossible slot and a 500 with the raw
        # parse error.
        # The round-trip also refuses '2026-1-5', which strptime accepts but
        # would be stored under a slot that history lookups never match.
        if not is_strict_iso_date(date):
            raise HTTPException(status_code=400, detail="Invalid date, expected a real date as YYYY-MM-DD")
    if timezone_name is not None:
        # Same check the schedule routes use, and before the charge for the
        # same reason as the date check above.
        try:
            validate_timezone_name(timezone_name)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    # Also before the charge: the list is copied into the stored brief, and it
    # had no limit, so a huge or junk list was billed and saved.
    try:
        user_focus_tickers = normalize_focus_tickers(user_focus_tickers)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    today = _today_for_timezone(timezone_name)
    if date is not None and not _is_today_or_adjacent(date, today):
        # Refuse rather than build a mixed-up brief: the agent always feeds in
        # today's live quotes and market movers, so a past brief mixed two days
        # and a future one came out empty, and both were charged 20 tokens.
        # Checked before the reuse lookup too, so the rule is the same for all.
        raise HTTPException(status_code=400, detail=DIGEST_TODAY_ONLY_DETAIL)
    digest_date = date or today
    span_type = span
    logger.info(
        "Digest request user_id=%s date=%s span=%s timezone=%s max_priority_tickers=%s",
        current_user.id,
        digest_date,
        span_type,
        timezone_name,
        max_priority_tickers,
    )

    if not fresh:
        # A re-read, a client retry or a proxy retry used to pay 20 tokens again
        # for the same brief. A lookup error only means we cannot prove a brief
        # exists, so it falls through to the normal paid path.
        try:
            existing = find_reusable_brief(
                db,
                current_user.id,
                digest_date=digest_date,
                span_type=span_type,
                user_note=user_note,
                narrative_style=narrative_style,
                user_focus_tickers=user_focus_tickers,
            )
        except Exception as e:
            logger.warning("Digest reuse lookup failed for user_id=%s: %s", current_user.id, e)
            existing = None
        if existing is not None:
            logger.info(
                "Digest reused user_id=%s execution_id=%s", current_user.id, existing.execution_id
            )
            item = _brief_item_to_response(existing)
            return DigestResponse(
                **item.model_dump(exclude={"created_at"}),
                reused=True,
                created_at=item.created_at,
            )

    try:
        result, metadata, execution_id, _slot = await run_and_store_digest(
            db,
            current_user.id,
            digest_date=digest_date,
            span_type=span_type,
            max_priority_tickers=max_priority_tickers,
            user_note=user_note,
            narrative_style=narrative_style,
            user_focus_tickers=user_focus_tickers,
        )
    except BriefInProgress as e:
        # Checked before the charge, with and without fresh=true: a second tab,
        # a client retry or a click during the scheduled run used to pay twice.
        raise HTTPException(
            status_code=409,
            detail=str(e),
            headers={"Retry-After": str(BRIEF_IN_PROGRESS_RETRY_AFTER_SECONDS)},
        )
    except InsufficientDigestBalance as e:
        # Only a failed balance check is a 402. Any other RuntimeError falls
        # through to the 500 handler below instead of telling users to buy tokens.
        raise HTTPException(
            status_code=402,
            detail=str(e),
        )
    except ImportError as e:
        logger.exception(
            "Digest module not available for user_id=%s date=%s span=%s timezone=%s: %s",
            current_user.id,
            digest_date,
            span_type,
            timezone_name,
            e,
        )
        raise HTTPException(status_code=503, detail="Digest service unavailable")
    except Exception as e:  # pragma: no cover - bubble to client
        logger.exception("Digest generation failed for user_id=%s: %s", current_user.id, e)
        # The error text can name internals ("database is locked", file paths),
        # so it stays in the log and the client gets a fixed message.
        raise HTTPException(status_code=500, detail="Digest generation failed")

    # Sent here, after the brief is saved and paid for, so the outcome can go in
    # the response. It used to be sent inside run_and_store_digest with the
    # result thrown away, so users did not know the brief was already mailed
    # and pressed "Email this brief" for a second copy.
    emailed = await email_new_brief(execution_id, current_user.id, getattr(current_user, "email", None))

    share_url = get_share_url(execution_id) if execution_id else None
    return DigestResponse(
        # BriefPage's "send email" button needs this id for a brief made just now.
        execution_id=execution_id,
        narrative=result.narrative,
        what_to_watch=result.what_to_watch,
        digest_date=result.digest_date,
        priority_tickers=result.priority_tickers,
        important_events=[
            event.model_dump() if hasattr(event, "model_dump") else event
            for event in (getattr(result, "important_events", None) or [])
        ],
        span_type=getattr(result, "span_type", "daily"),
        span_label=getattr(result, "span_label", "Daily"),
        references=[r.model_dump() for r in (result.references or [])] if hasattr(result, "references") else None,
        resources=getattr(result, "resources", None),
        agent_steps=getattr(result, "agent_steps", None),
        user_note=user_note,
        narrative_style=narrative_style,
        user_focus_tickers=user_focus_tickers,
        raw_metadata=metadata,
        share_url=share_url,
        focus_snapshot=getattr(result, "focus_snapshot", None),
        emailed=emailed,
    )


@router.get("/digest/history/dates", response_model=DigestDatesResponse)
def get_digest_dates(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    days: int = Query(90, ge=1, le=365, description="Look back this many days from today for digest history"),
    timezone_name: Optional[str] = Query(
        None,
        alias="timezone",
        max_length=64,
        description="Optional IANA timezone name from the client, used to group daily briefs by local day.",
    ),
):
    """
    Return dates (YYYY-MM-DD) that have at least one digest, and how many briefs per date.
    """
    dates, count_by_date = svc_get_digest_dates(db, current_user.id, days, timezone_name=timezone_name)
    return DigestDatesResponse(dates=dates, count_by_date=count_by_date)


def _validate_slot(slot: str) -> None:
    """Slot is YYYY-MM-DD (daily) or w:YYYY-MM-DD (weekly)."""
    day = slot[2:] if slot.startswith("w:") else slot
    if not is_strict_iso_date(day):
        raise ValueError(f"invalid slot {slot!r}")


def _brief_item_to_response(b) -> DigestBriefItem:
    """Map service DigestBriefItem to Pydantic DigestBriefItem."""
    share_url = get_share_url(b.execution_id)
    return DigestBriefItem(
        execution_id=b.execution_id,
        created_at=b.created_at,
        narrative=b.narrative,
        what_to_watch=b.what_to_watch,
        digest_date=b.digest_date,
        span_type=b.span_type,
        span_label=b.span_label,
        priority_tickers=b.priority_tickers,
        important_events=b.important_events,
        user_note=b.user_note,
        narrative_style=b.narrative_style,
        user_focus_tickers=b.user_focus_tickers,
        references=b.references,
        resources=b.resources,
        agent_steps=b.agent_steps,
        raw_metadata=b.raw_metadata,
        share_url=share_url,
        focus_snapshot=(b.raw_metadata or {}).get("focus_snapshot") if b.raw_metadata else None,
    )


@router.get("/digest/history/{date}", response_model=DigestListForDateResponse)
def get_digests_for_date(
    date: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    timezone_name: Optional[str] = Query(
        None,
        alias="timezone",
        max_length=64,
        description="Optional IANA timezone name from the client, used for daily local-day history lookup.",
    ),
):
    """
    Return all stored briefs for the given slot for the current user, newest first.
    Slot: YYYY-MM-DD (daily) or w:YYYY-MM-DD (weekly ending that date). Does not re-run the digest workflow.
    """
    try:
        _validate_slot(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid slot format, expected YYYY-MM-DD or w:YYYY-MM-DD")

    try:
        brief_objs = svc_get_digests_for_date(db, current_user.id, date, timezone_name=timezone_name)
    except DateOutOfRangeError:
        raise HTTPException(status_code=400, detail="Date is out of range")
    briefs = [_brief_item_to_response(b) for b in brief_objs]
    return DigestListForDateResponse(date=date, briefs=briefs)


DELETE_BRIEF_NOT_FOUND_DETAIL = "Brief not found or you do not have permission to delete it"
DELETE_BRIEF_RUNNING_DETAIL = "This brief is still being made. Wait for it to finish, then delete it."
DELETE_BRIEF_RESPONSES = {
    404: {
        "description": "No such brief, or it belongs to someone else.",
        "content": {"application/json": {"example": {"detail": DELETE_BRIEF_NOT_FOUND_DETAIL}}},
    },
    409: {
        "description": "The brief is still being made. Deleting it now would lose its refund if it fails.",
        "content": {"application/json": {"example": {"detail": DELETE_BRIEF_RUNNING_DETAIL}}},
    },
}


@router.delete("/digest/briefs/{execution_id}", status_code=204, responses=DELETE_BRIEF_RESPONSES)
def delete_brief(
    execution_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a User Daily Brief by execution_id. Only the creator can delete.

    Returns 204 on success, 404 if not found, 409 if the brief is still being made.
    A failed brief is refunded before it is deleted.
    """
    try:
        deleted = svc_delete_brief(db, current_user.id, execution_id)
    except BriefStillRunning:
        raise HTTPException(status_code=409, detail=DELETE_BRIEF_RUNNING_DETAIL)
    if not deleted:
        raise HTTPException(status_code=404, detail=DELETE_BRIEF_NOT_FOUND_DETAIL)


# Per-user cap on "Email this brief". Every send uses the email quota shared
# with report, watchlist and contact emails, and before this a script (or a
# user pressing the button while a slow SMTP server hung) could send without
# limit. Like the contact form limit this is per worker process and a restart
# clears it; good enough to stop a loop without adding Redis.
# The limit numbers and 429 message live in api_docs.py so the public docs can
# quote them without an import loop.
_SEND_EMAIL_RATE_LIMIT_MAX_KEYS = 10_000
SEND_EMAIL_UNKNOWN_MESSAGE = "Your brief may have been sent. Please don't resend it."
# A sure failure (refused connection, rejected login) is often brief; tell
# clients when trying again is worth it.
SEND_EMAIL_FAILED_RETRY_AFTER_SECONDS = 60
SEND_EMAIL_NOT_YOURS_DETAIL = "Brief not found or you do not have permission to email it"
SEND_EMAIL_NO_BRIEF_DETAIL = "Brief not found"
SEND_EMAIL_NOT_CONFIGURED_DETAIL = "Email is not set up"
SEND_EMAIL_FAILED_DETAIL = "We couldn't send your brief. Please try again in a minute."

# Without this map the public docs showed only 204 and 422, so agents had no
# way to know a 202 means "may have been sent, don't resend".
SEND_EMAIL_RESPONSES = {
    202: {
        "description": "The send timed out after the mail server may have taken it. Do not resend.",
        "content": {"application/json": {"example": {
            "ok": True, "status": UNKNOWN, "message": SEND_EMAIL_UNKNOWN_MESSAGE,
        }}},
    },
    404: {
        "description": f'"{SEND_EMAIL_NOT_YOURS_DETAIL}" when the brief is not yours or does not '
                       f'exist; "{SEND_EMAIL_NO_BRIEF_DETAIL}" when the run never saved a brief. '
                       "Resending will not help.",
        "content": {"application/json": {"example": {"detail": SEND_EMAIL_NOT_YOURS_DETAIL}}},
    },
    429: {
        "description": f"More than {SEND_EMAIL_RATE_LIMIT_MAX} sends in "
                       f"{SEND_EMAIL_RATE_LIMIT_WINDOW_SECONDS // 60} minutes; wait the Retry-After "
                       "header (seconds).",
        "headers": {"Retry-After": {"description": "Seconds to wait", "schema": {"type": "integer"}}},
        "content": {"application/json": {"example": {"detail": SEND_EMAIL_RATE_LIMITED_MESSAGE}}},
    },
    503: {
        "description": f'"{SEND_EMAIL_NOT_CONFIGURED_DETAIL}" means no mail service or no usable '
                       f'address on the account (do not retry). "{SEND_EMAIL_FAILED_DETAIL}" means '
                       "nothing was sent; retry after the Retry-After header.",
        "headers": {"Retry-After": {"description": "Seconds to wait (failed sends only)",
                                    "schema": {"type": "integer"}}},
        "content": {"application/json": {"example": {"detail": SEND_EMAIL_FAILED_DETAIL}}},
    },
}

# Indirection so tests can move the clock without sleeping.
_clock = time.monotonic

_send_email_slots = SlotLimit(
    SEND_EMAIL_RATE_LIMIT_MAX,
    SEND_EMAIL_RATE_LIMIT_WINDOW_SECONDS,
    _SEND_EMAIL_RATE_LIMIT_MAX_KEYS,
    clock=lambda: _clock(),
)


def reset_send_email_rate_limit() -> None:
    """Clear all "Email this brief" limiter state (used by tests)."""
    _send_email_slots.clear()


@router.post("/digest/briefs/{execution_id}/send-email", status_code=204, responses=SEND_EMAIL_RESPONSES)
def send_brief_email(
    execution_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Email a User Daily Brief to the current user's email address.
    Only the brief owner can trigger this. Answers 204 when sent, 202 when the
    send timed out and may have gone out (do not resend), 404 when the brief
    is missing, 429 over 5 sends per 10 minutes, and 503 when email is not set
    up or the send failed (the latter with Retry-After).
    """
    ex = (
        db.query(Execution)
        .filter(
            Execution.id == execution_id,
            Execution.execution_type == "daily_digest",
            Execution.subject_type == "user_date",
            Execution.creator_id == current_user.id,
        )
        .first()
    )
    if not ex:
        raise HTTPException(status_code=404, detail=SEND_EMAIL_NOT_YOURS_DETAIL)

    key = str(current_user.id)
    # Check and record in one step so parallel requests can't all slip under
    # the limit; the hit is taken back below unless something may have gone out.
    wait = _send_email_slots.try_take(key)
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=SEND_EMAIL_RATE_LIMITED_MESSAGE,
            headers={"Retry-After": str(wait)},
        )

    outcome = FAILED
    try:
        outcome = deliver_daily_digest_email_to_user(execution_id, current_user.email or "")
    except Exception:
        # Log details server-side only, so SMTP/API errors never reach the client.
        logger.exception("Brief email send failed: execution_id=%s", execution_id)
    finally:
        if outcome not in (SENT, UNKNOWN):
            # Nothing went out, so this try must not use up the user's sends.
            _send_email_slots.give_back(key)

    if outcome == SENT:
        return None
    if outcome == UNKNOWN:
        # The send timed out after the mail server may have taken it. The old
        # 503 here made users resend and get the brief twice.
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"ok": True, "status": UNKNOWN, "message": SEND_EMAIL_UNKNOWN_MESSAGE},
        )
    if outcome == NO_BRIEF:
        # The run exists but never saved its Report, so there is nothing to send.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=SEND_EMAIL_NO_BRIEF_DETAIL)
    if outcome == NOT_CONFIGURED:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=SEND_EMAIL_NOT_CONFIGURED_DETAIL)
    if outcome != FAILED:
        logger.error("Brief email: unexpected delivery outcome %r", outcome)
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=SEND_EMAIL_FAILED_DETAIL,
        headers={"Retry-After": str(SEND_EMAIL_FAILED_RETRY_AFTER_SECONDS)},
    )
