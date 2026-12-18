"""
Auth business logic: registration, login, account deletion, Google OAuth.
Routers call this service and map results/exceptions to HTTP responses.
"""

import secrets
from typing import Optional, Tuple
from urllib.parse import urlencode

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import (
    PASSWORD_TOO_LONG_MESSAGE,
    create_access_token,
    hash_password,
    password_too_long,
    verify_password,
)
from config import MAJOR_TICKERS
from models.db_models import User
from services import login_limiter
from services.admin_actions import AdminConflict, fail_dead_chat_turns, prepare_user_deletion
from services.email_service import send_welcome_email
from services.subscription_service import subscribe_many
from services.user_profile_service import ensure_profile_exists


class AuthError(Exception):
    """Raised for auth failures; router maps to HTTPException(status_code, detail)."""

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class PasswordTriesLocked(AuthError):
    """Too many wrong passwords for this email or IP; retry_after is seconds."""

    def __init__(self, retry_after: int):
        super().__init__(429, login_limiter.LOCKED_MESSAGE)
        self.retry_after = retry_after


def check_password_limited(user: User, password: str, ip: Optional[str]) -> bool:
    """verify_password behind the login limit; True if the password is right.

    PATCH /api/me and DELETE /api/auth/account check the current password too,
    and before T-481 had no limit there, so a stolen session token could guess
    the password at full speed (and a hit on PATCH /me signs the owner out).
    They share login's per-email count, so 10 wrong tries across all three
    routes lock the email. Raises PasswordTriesLocked before any bcrypt work.
    """
    ip = ip or "unknown"
    wait = login_limiter.try_begin(user.email, ip)
    if wait is not None:
        raise PasswordTriesLocked(wait)
    try:
        ok = verify_password(password, user.hashed_password)
    except BaseException:
        login_limiter.undo_try(user.email, ip)
        raise
    if ok:
        login_limiter.record_success(user.email, ip)
    # A wrong password keeps the slot try_begin took.
    return ok


# Default token balance for new users
DEFAULT_TOKEN_BALANCE = 1000

# Min password length for registration
MIN_PASSWORD_LENGTH = 6


DEFAULT_SIGNUP_TICKERS = tuple(MAJOR_TICKERS)


def _create_account(user: User, db: Session) -> None:
    """Save a new user with its profile and default subscriptions in one commit.

    Nothing commits before the final db.commit(), so an IntegrityError (a sign-up
    race on users.email or google_id) leaves it all unwritten. The error is left
    to the caller, since register and google_callback answer it differently.
    """
    db.add(user)
    db.flush()
    ensure_profile_exists(db, user.id)
    subscribe_many(
        db,
        user.id,
        DEFAULT_SIGNUP_TICKERS,
        email_updates=False,
    )
    db.commit()


def register(email: str, password: str, db: Session) -> Tuple[str, int, str]:
    """
    Register a new user. Returns (access_token, user_id, email).
    Raises AuthError(400, ...) for validation, AuthError(409, ...) if email already registered.
    """
    email = email.strip().lower()
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(400, "Password must be at least 6 characters")
    if password_too_long(password):
        raise AuthError(400, PASSWORD_TOO_LONG_MESSAGE)
    existing = db.query(User).filter(User.email == email).first()
    if existing:
        raise AuthError(409, "Email already registered")
    user = User(
        email=email,
        hashed_password=hash_password(password),
        token_balance=DEFAULT_TOKEN_BALANCE,
    )
    try:
        _create_account(user, db)
    except IntegrityError:
        # A double-clicked "Sign up" (or a browser retry) sends two requests
        # that both pass the existence check above, since bcrypt takes ~0.2 s
        # in between. The loser then hits the unique users.email constraint.
        # The rollback drops this request's user, profile and default
        # subscriptions together (nothing above commits on its own), and the
        # caller gets the same answer as a normal duplicate instead of a 500.
        db.rollback()
        raise AuthError(409, "Email already registered")
    db.refresh(user)
    try:
        send_welcome_email(user.email)
    except Exception:
        pass
    token = create_access_token(user.auth_subject)
    return token, user.id, user.email


def login(email: str, password: str, db: Session) -> Tuple[str, int, str]:
    """
    Authenticate user. Returns (access_token, user_id, email).
    Raises AuthError(401, "Invalid email or password") on failure.
    """
    email = email.strip().lower()
    user = db.query(User).filter(User.email == email).first()
    if not user or not user.hashed_password or not verify_password(password, user.hashed_password):
        raise AuthError(401, "Invalid email or password")
    token = create_access_token(user.auth_subject)
    return token, user.id, user.email


def delete_account(user: User, password: Optional[str], db: Session, *, ip: Optional[str] = None) -> None:
    """
    Delete the current user's account. Irreversible.
    For password users, password must be provided and correct.
    Raises AuthError(400, ...) or AuthError(401, ...) on validation failure, and
    AuthError(409, ...) while the user's analysis or chat is still running or
    they are the last administrator; nothing is deleted then.
    """
    if user.hashed_password:
        if not password:
            raise AuthError(400, "Password required for account deletion")
        if not check_password_limited(user, password, ip):
            raise AuthError(401, "Invalid password")
    # Same checks as the admin delete: the cascade would remove a running
    # analysis, its one-run lock and running chat turns while the worker keeps
    # spending on LLM calls.
    user_id = user.id
    fail_dead_chat_turns(db, user_id)
    try:
        user = prepare_user_deletion(db, user_id, own_account=True)
    except (AdminConflict, LookupError) as exc:
        db.rollback()
        raise AuthError(404 if isinstance(exc, LookupError) else 409, str(exc)) from exc
    except Exception:
        db.rollback()
        raise
    db.delete(user)
    db.commit()


def _link_existing_google_user(user: User, google_user_id: str, db: Session) -> None:
    """Check and, if needed, attach the Google identity to an existing account."""
    if user.google_id and user.google_id != google_user_id:
        raise AuthError(409, "Google identity does not match this account")
    if not user.google_id:
        user.google_id = google_user_id
        db.commit()
        db.refresh(user)


def get_google_auth_url(client_id: str, redirect_uri: str, state: Optional[str] = None) -> str:
    """Build Google OAuth 2.0 authorization URL. state is generated if not provided."""
    if not state:
        state = secrets.token_urlsafe(32)
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"


def google_callback(
    code: str,
    db: Session,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
 ) -> Tuple[User, str, bool]:
    """
    Exchange Google OAuth code for user and JWT. Returns (user, access_token, is_new_user).
    Creates user if first Google login. Sends welcome email for new users (best effort).
    Raises AuthError on configuration or token/email failure.
    """
    if not client_id or not client_secret or not redirect_uri:
        raise AuthError(500, "Google OAuth not configured")

    import requests as http_requests
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token

    token_url = "https://oauth2.googleapis.com/token"
    token_data = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    token_response = http_requests.post(token_url, data=token_data, timeout=30)
    token_response.raise_for_status()
    tokens = token_response.json()
    id_token_jwt = tokens.get("id_token")
    if not id_token_jwt:
        raise AuthError(400, "Google did not return an ID token")

    id_info = id_token.verify_oauth2_token(
        id_token_jwt,
        google_requests.Request(),
        client_id,
        clock_skew_in_seconds=10,
    )
    google_user_id = id_info["sub"]
    email = (id_info.get("email") or "").strip().lower()
    name = id_info.get("name")
    if not email:
        raise AuthError(400, "Email not provided by Google")
    if id_info.get("email_verified") is not True:
        raise AuthError(400, "Google email is not verified")

    user = db.query(User).filter(User.email == email).first()
    is_new_user = False
    if user:
        _link_existing_google_user(user, google_user_id, db)
    else:
        is_new_user = True
        user = User(
            email=email,
            name=name,
            google_id=google_user_id,
            hashed_password=None,
            token_balance=DEFAULT_TOKEN_BALANCE,
        )
        try:
            _create_account(user, db)
        except IntegrityError:
            # Two callbacks for the same first Google sign-in (double-click,
            # browser retry, or a password sign-up landing at the same moment)
            # can both miss the lookup above; the loser hits the unique email
            # or google_id constraint. Roll back this request's half-written
            # user, profile and subscriptions, then treat the winner's row as
            # an existing user so this request still logs in.
            db.rollback()
            user = db.query(User).filter(User.email == email).first()
            if user is None:
                # The clash was on google_id under a different email (the
                # Google account's email changed). Guessing which account to
                # log into would be wrong, so fail like any other bad login.
                raise AuthError(409, "Google identity does not match this account")
            is_new_user = False
            _link_existing_google_user(user, google_user_id, db)
        else:
            db.refresh(user)
            try:
                send_welcome_email(email)
            except Exception:
                pass

    token = create_access_token(user.auth_subject)
    return user, token, is_new_user
