"""The 429 answer and its OpenAPI entry for routes limited by a wait-and-retry lock.

Login, PATCH /api/me and DELETE /api/auth/account share the login lock (T-481),
and sign-up has its own per-IP limit (T-526). Each once built the same 429 and
the same docs entry by hand, so the Retry-After header could go missing from one
of them without anyone noticing.
"""

from fastapi import HTTPException, status

from services import login_limiter

RETRY_AFTER_HEADER_DOC = {
    "Retry-After": {"description": "Seconds to wait before trying again.", "schema": {"type": "integer"}}
}


def password_locked_http(retry_after: int, detail: str = login_limiter.LOCKED_MESSAGE) -> HTTPException:
    """The 429 to raise, telling the caller how many seconds to wait."""
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail,
        headers={"Retry-After": str(retry_after)},
    )


def password_locked_response(description: str, detail: str = login_limiter.LOCKED_MESSAGE) -> dict:
    """The OpenAPI `responses` entry for that 429, with the Retry-After header listed."""
    return {
        "description": description,
        "content": {"application/json": {"example": {"detail": detail}}},
        "headers": RETRY_AFTER_HEADER_DOC,
    }
