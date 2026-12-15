"""Contact form submission – sends email to admin."""

import logging
import threading
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field, ValidationInfo, field_validator

from services.email_service import (
    FAILED,
    NOT_CONFIGURED,
    SENT,
    UNKNOWN,
    deliver_contact_form_email,
)
from services.rate_window import SlidingWindow, client_ip

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Contact"])

# The route needs no sign-in and every POST sends one email, so without caps
# anyone could script ~1 MB emails (nginx's default body limit) to the admin
# inbox and burn the send quota shared with report and digest emails.
NAME_MAX_LENGTH = 200
EMAIL_MAX_LENGTH = 254  # RFC 5321 limit on a full address
MESSAGE_MAX_LENGTH = 5000


class ContactRequest(BaseModel):
    name: str = Field(default="", max_length=NAME_MAX_LENGTH)
    email: EmailStr = Field(max_length=EMAIL_MAX_LENGTH)
    message: str = Field(default="", max_length=MESSAGE_MAX_LENGTH)

    # Runs before the max_length checks (and EmailStr parsing) so the 422 the
    # contact page shows names the field in a plain sentence, instead of
    # pydantic's "String should have at most 5000 characters". Field(max_length)
    # stays so the limits are in the API docs. Same approach as chat (T-76).
    @field_validator("name", "email", "message", mode="before")
    @classmethod
    def _not_too_long(cls, value: Any, info: ValidationInfo) -> Any:
        limit, label = _FIELD_LIMITS[info.field_name]
        if isinstance(value, str) and len(value) > limit:
            raise ValueError(f"{label} is too long (max {limit:,} characters)")
        return value


_FIELD_LIMITS = {
    "name": (NAME_MAX_LENGTH, "Name"),
    "email": (EMAIL_MAX_LENGTH, "Email"),
    "message": (MESSAGE_MAX_LENGTH, "Message"),
}


# Simple sliding-window limit: RATE_LIMIT_MAX submissions per client IP per
# RATE_LIMIT_WINDOW_SECONDS. The state lives in this process's memory, so it
# is per worker process: with N uvicorn workers a client can get up to N times
# the limit, and a restart clears it. Good enough to stop a single script from
# flooding the inbox without adding a dependency or Redis round-trip.
RATE_LIMIT_MAX = 5
RATE_LIMIT_WINDOW_SECONDS = 600
# Bound on how many distinct IPs we track, so a flood of spoofed/rotating
# addresses can't grow this dict without limit.
_RATE_LIMIT_MAX_KEYS = 10_000

# Also shown in the public API docs (api_docs.py imports it).
RATE_LIMITED_MESSAGE = "Too many messages sent. Please wait a few minutes and try again."

# Indirection so tests can move the clock without sleeping.
_clock = time.monotonic

_hits = SlidingWindow(RATE_LIMIT_WINDOW_SECONDS, _RATE_LIMIT_MAX_KEYS, clock=lambda: _clock())
_hits_lock = threading.Lock()


def reset_rate_limit() -> None:
    """Clear all limiter state (used by tests)."""
    with _hits_lock:
        _hits.clear()


def _check_rate_limit(ip: str) -> bool:
    """Record a hit for `ip`; return False if it is over the limit."""
    with _hits_lock:
        if _hits.count(ip) >= RATE_LIMIT_MAX:
            return False
        _hits.add(ip)
        return True


@router.post("/contact")
def submit_contact(req: ContactRequest, request: Request):
    """
    Submit the contact form. Sends an email to the admin with name, email, and message.
    No authentication required; rate limited per client IP.
    """
    if not _check_rate_limit(client_ip(request)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=RATE_LIMITED_MESSAGE,
            headers={"Retry-After": str(RATE_LIMIT_WINDOW_SECONDS)},
        )
    try:
        outcome = deliver_contact_form_email(
            name=(req.name or "").strip(),
            email=req.email.strip(),
            message=(req.message or "").strip(),
        )
    except Exception:
        # Log the details server-side only; the client gets a fixed message so
        # SMTP/API errors (hosts, credentials, provider responses) never leak.
        logger.exception("Contact form email send failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to send message. Please try again or email us directly.",
        ) from None
    if outcome == SENT:
        return {"ok": True, "status": SENT, "message": "Message sent successfully."}
    if outcome == UNKNOWN:
        # The send timed out after the server may have accepted it. An error
        # here made visitors resend and the admin got the same message twice,
        # so answer 202 (accepted, result not known) and ask them not to resend.
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "ok": True,
                "status": UNKNOWN,
                "message": "Your message may have been sent. Please don't resend it; "
                "email us directly if you hear nothing.",
            },
        )
    if outcome == NOT_CONFIGURED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email service is not configured. Please try again later or email us directly.",
        )
    if outcome != FAILED:
        logger.error("Contact form: unexpected delivery outcome %r", outcome)
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="We couldn't send your message. Please try again or email us directly.",
    )
