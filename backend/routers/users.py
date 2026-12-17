"""User registration and login."""

import os
import hashlib
import logging
import math
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr
from sqlalchemy.orm import Session

from auth import SESSION_REQUIRED_MESSAGE, get_current_user_session_only
from config import get_frontend_url
from database import get_db
from models.db_models import User, OAuthState
from services import login_limiter
from services.admin_actions import OWN_ACCOUNT_RUNNING_ANALYSIS_MESSAGE
from services.rate_window import SlidingWindow, client_ip
from services.auth_service import (
    AuthError,
    PasswordTriesLocked,
    delete_account as auth_delete_account,
    get_google_auth_url,
    google_callback as auth_google_callback,
    login as auth_login,
    register as auth_register,
)

router = APIRouter(prefix="/api/auth", tags=["Authentication"])

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", "")
FRONTEND_URL = get_frontend_url()


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class DeleteAccountRequest(BaseModel):
    password: Optional[str] = None


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: int
    email: str


def _error_example(description: str, detail: str) -> dict:
    return {"description": description, "content": {"application/json": {"example": {"detail": detail}}}}


def _auth_error_to_http(e: AuthError) -> HTTPException:
    if isinstance(e, PasswordTriesLocked):
        return HTTPException(status_code=e.status_code, detail=e.detail, headers={"Retry-After": str(e.retry_after)})
    return HTTPException(status_code=e.status_code, detail=e.detail)


# Sign-up limit (T-526). Every new account gets free tokens and a welcome email
# to whatever address was typed, and a scout made 60 accounts from one client in
# a row. Only sign-ups that create an account count, so short passwords and
# "Email already registered" don't use a slot. In memory and per worker process,
# like the contact and login limits: a restart clears it.
REGISTER_RATE_LIMIT_MAX = 3
REGISTER_RATE_LIMIT_WINDOW_SECONDS = 3600
_REGISTER_RATE_LIMIT_MAX_KEYS = 10_000
# Also shown in the public API docs (api_docs.py imports it).
REGISTER_RATE_LIMITED_MESSAGE = (
    "Too many new accounts from this address. Please wait an hour and try again."
)

# Indirection so tests can move the clock without sleeping.
_register_clock = time.monotonic
_register_hits = SlidingWindow(
    REGISTER_RATE_LIMIT_WINDOW_SECONDS, _REGISTER_RATE_LIMIT_MAX_KEYS, clock=lambda: _register_clock()
)
_register_lock = threading.Lock()


def reset_register_rate_limit() -> None:
    """Clear all sign-up limit state (used by tests)."""
    with _register_lock:
        _register_hits.clear()


def _register_try_begin(ip: str) -> Optional[int]:
    """Take a sign-up slot for `ip`, or return the seconds to wait if none is free.

    The slot is taken in the same locked step as the check, so a burst of
    parallel sign-ups can't all see a free slot before any is counted; a
    sign-up that then fails hands its slot back with _register_undo.
    """
    with _register_lock:
        if _register_hits.count(ip) >= REGISTER_RATE_LIMIT_MAX:
            wait = _register_hits.wait_seconds(ip, REGISTER_RATE_LIMIT_MAX)
            return max(1, math.ceil(wait))
        _register_hits.add(ip)
        return None


def _register_undo(ip: str) -> None:
    with _register_lock:
        _register_hits.remove_latest(ip)


REGISTER_RESPONSES = {
    400: _error_example("The password is too short or too long.", "Password must be at least 6 characters"),
    409: _error_example("An account with this email already exists.", "Email already registered"),
    429: {
        **_error_example(
            f"Too many new accounts from this address ({REGISTER_RATE_LIMIT_MAX} per "
            f"{REGISTER_RATE_LIMIT_WINDOW_SECONDS // 60} minutes). "
            "Wait the number of seconds in the Retry-After header.",
            REGISTER_RATE_LIMITED_MESSAGE,
        ),
        "headers": {"Retry-After": {"description": "Seconds to wait before trying again.", "schema": {"type": "integer"}}},
    },
}


@router.post("/register", response_model=TokenResponse, responses=REGISTER_RESPONSES)
def register(req: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    """Register a new user. At most 3 new accounts per IP address per hour, then 429 with Retry-After."""
    ip = client_ip(request)
    # Checked before auth_register so a refused sign-up runs no bcrypt, writes
    # no account and sends no welcome email.
    wait = _register_try_begin(ip)
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=REGISTER_RATE_LIMITED_MESSAGE,
            headers={"Retry-After": str(wait)},
        )
    try:
        token, user_id, email = auth_register(req.email, req.password, db)
    except AuthError as e:
        _register_undo(ip)
        raise _auth_error_to_http(e)
    except BaseException:
        _register_undo(ip)
        raise
    return TokenResponse(access_token=token, user_id=user_id, email=email)


LOGIN_RESPONSES = {
    401: _error_example("Wrong email or password.", "Invalid email or password"),
    429: {
        **_error_example(
            "Too many failed tries for this email (10) or from this address (30) in 15 minutes. "
            "Wait the number of seconds in the Retry-After header.",
            login_limiter.LOCKED_MESSAGE,
        ),
        "headers": {"Retry-After": {"description": "Seconds to wait before trying again.", "schema": {"type": "integer"}}},
    },
}


@router.post("/login", response_model=TokenResponse, responses=LOGIN_RESPONSES)
def login(req: LoginRequest, request: Request, db: Session = Depends(get_db)):
    """Login and return JWT token. Repeated wrong passwords get 429 with Retry-After."""
    ip = client_ip(request)
    # Checked before auth_login so a locked request runs no bcrypt and the
    # answer is the same whether the password, or even the account, is real.
    # try_begin also counts this try in the same step, so a burst of parallel
    # wrong passwords can't all see "not locked" before any is counted.
    wait = login_limiter.try_begin(req.email, ip)
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=login_limiter.LOCKED_MESSAGE,
            headers={"Retry-After": str(wait)},
        )
    try:
        token, user_id, email = auth_login(req.email, req.password, db)
    except AuthError as e:
        # A wrong password keeps its slot; any other answer gives it back.
        if e.status_code != status.HTTP_401_UNAUTHORIZED:
            login_limiter.undo_try(req.email, ip)
        raise _auth_error_to_http(e)
    except BaseException:
        login_limiter.undo_try(req.email, ip)
        raise
    login_limiter.record_success(req.email, ip)
    return TokenResponse(access_token=token, user_id=user_id, email=email)


# Listed by hand because these come from AuthError / reject_api_key, which
# FastAPI cannot see; without them the spec showed only 204 and 422, and agents
# reading it sent no body and never learned about the 409 guard from T-251.
DELETE_ACCOUNT_RESPONSES = {
    400: _error_example(
        "Password users must send their password in the body.",
        "Password required for account deletion",
    ),
    401: _error_example("The password is wrong, or the session token is missing or invalid.", "Invalid password"),
    403: _error_example("Called with an API key; this needs a signed-in session (JWT).", SESSION_REQUIRED_MESSAGE),
    409: _error_example(
        "Nothing was deleted: an analysis or chat is still running, or this is the last administrator.",
        OWN_ACCOUNT_RUNNING_ANALYSIS_MESSAGE,
    ),
    429: {
        **_error_example(
            "Too many wrong passwords for this email (10, shared with login) or from this address (30) "
            "in 15 minutes. Nothing was deleted. Wait the number of seconds in the Retry-After header.",
            login_limiter.LOCKED_MESSAGE,
        ),
        "headers": LOGIN_RESPONSES[429]["headers"],
    },
}


@router.delete(
    "/account",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=DELETE_ACCOUNT_RESPONSES,
)
def delete_account(
    req: DeleteAccountRequest,
    request: Request,
    current_user: User = Depends(get_current_user_session_only),
    db: Session = Depends(get_db),
):
    """Delete the current user's account. Requires password for password users. Irreversible.
    Wrong passwords count toward the login limit (429 with Retry-After)."""
    try:
        auth_delete_account(current_user, req.password, db, ip=client_ip(request))
        return None
    except AuthError as e:
        raise _auth_error_to_http(e)


@router.get("/google")
def google_login(request: Request, db: Session = Depends(get_db)):
    """Initiate Google OAuth flow."""
    if not GOOGLE_CLIENT_ID or not GOOGLE_REDIRECT_URI:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Google OAuth not configured",
        )
    nonce = secrets.token_urlsafe(32)
    db.query(OAuthState).filter(OAuthState.expires_at < datetime.utcnow()).delete()
    db.add(OAuthState(nonce_hash=hashlib.sha256(nonce.encode()).hexdigest(),
                      expires_at=datetime.utcnow() + timedelta(minutes=10)))
    db.commit()
    response = RedirectResponse(url=get_google_auth_url(GOOGLE_CLIENT_ID, GOOGLE_REDIRECT_URI, nonce))
    secure = GOOGLE_REDIRECT_URI.startswith("https://")
    response.set_cookie(_oauth_cookie_name(), nonce, max_age=600, httponly=True,
                        secure=secure, samesite="lax", path="/")
    return response


def _oauth_cookie_name():
    return "__Host-flowdeck-oauth-state" if GOOGLE_REDIRECT_URI.startswith("https://") else "flowdeck-oauth-state"


@router.get("/google/callback")
def google_callback_route(request: Request, code: str, state: Optional[str] = None, db: Session = Depends(get_db)):
    """Handle Google OAuth callback."""
    try:
        cookie = request.cookies.get(_oauth_cookie_name())
        if not state or not cookie or not secrets.compare_digest(state, cookie):
            raise AuthError(400, "Invalid OAuth state")
        consumed = db.query(OAuthState).filter(
            OAuthState.nonce_hash == hashlib.sha256(state.encode()).hexdigest(),
            OAuthState.expires_at > datetime.utcnow(),
        ).delete()
        db.commit()
        if consumed != 1:
            raise AuthError(400, "Expired or reused OAuth state")
        user, jwt_token, is_new_user = auth_google_callback(
            code,
            db,
            client_id=GOOGLE_CLIENT_ID,
            client_secret=GOOGLE_CLIENT_SECRET,
            redirect_uri=GOOGLE_REDIRECT_URI,
        )
        is_new_flag = "1" if is_new_user else "0"
        # Fragment (#) is never sent to servers, proxies or Referer headers, so the
        # token stays out of access logs. Values are urlencoded (emails may hold "&").
        fragment = urlencode({"token": jwt_token, "email": user.email, "user_id": user.id, "is_new": is_new_flag})
        redirect_url = f"{FRONTEND_URL}/auth/callback#{fragment}"
        response = RedirectResponse(url=redirect_url)
        response.delete_cookie(_oauth_cookie_name(), path="/")
        return response
    except AuthError:
        # Fixed codes only: raw error text can carry provider details and ends up in logs.
        return RedirectResponse(url=f"{FRONTEND_URL}/auth/callback?error=auth_failed")
    except Exception:
        logging.getLogger(__name__).exception("Google OAuth callback failed")
        return RedirectResponse(url=f"{FRONTEND_URL}/auth/callback?error=server_error")
