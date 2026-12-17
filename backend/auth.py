"""JWT authentication utilities."""

import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import jwt
from jwt import PyJWTError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database import get_db
from models.db_models import User
from utils.time_utils import as_utc

logger = logging.getLogger(__name__)

# Secret for JWT signing. In production, use a strong env var.
JWT_SECRET = os.environ.get("JWT_SECRET", "").strip()
if not JWT_SECRET and os.environ.get("FLOWDECK_ENV") == "development":
    JWT_SECRET = secrets.token_urlsafe(48)  # ephemeral development sessions


def validate_auth_configuration() -> None:
    if len(JWT_SECRET) < 32 or JWT_SECRET in {
        "flowdeck-dev-secret-change-in-production", "your-secret-key-change-in-production"
    }:
        raise RuntimeError("Set JWT_SECRET to a strong random secret of at least 32 characters")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = 60 * 24 * 7  # 7 days

http_bearer = HTTPBearer(auto_error=False)


# bcrypt only uses the first 72 bytes of a password. bcrypt 4 silently drops
# the rest; bcrypt 5 raises ValueError instead, which surfaced as a 500.
MAX_PASSWORD_BYTES = 72
PASSWORD_TOO_LONG_MESSAGE = f"Password must be at most {MAX_PASSWORD_BYTES} bytes"


def password_too_long(password: str) -> bool:
    """True when the UTF-8 form of the password is longer than bcrypt can use."""
    return len(password.encode("utf-8")) > MAX_PASSWORD_BYTES


def hash_password(password: str) -> str:
    # Callers must reject long passwords first (register, password change);
    # this is a backstop so we never store a hash of a silently cut password.
    if password_too_long(password):
        raise ValueError(PASSWORD_TOO_LONG_MESSAGE)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    # Accounts created while we ran bcrypt 4 may have >72-byte passwords, and
    # bcrypt 4 hashed only their first 72 bytes. Cutting to 72 bytes here gives
    # the same result as bcrypt 4 did, and keeps those users able to log in on
    # bcrypt 5, which would otherwise raise ValueError (a 500) for them.
    candidate = plain.encode("utf-8")[:MAX_PASSWORD_BYTES]
    try:
        return bcrypt.checkpw(candidate, hashed.encode("utf-8"))
    except ValueError:
        # A malformed stored hash ("Invalid salt") cannot be checked; treat it
        # as a failed match rather than a server error.
        return False


def create_access_token(subject: str) -> str:
    validate_auth_configuration()
    expire = datetime.now(timezone.utc) + timedelta(minutes=JWT_EXPIRE_MINUTES)
    # iat lets a password change cut off tokens issued before it (see
    # token_issued_after_password_change). Whole seconds, as JWT expects.
    issued_at = int(datetime.now(timezone.utc).timestamp())
    to_encode = {"sub": subject, "exp": expire, "iat": issued_at}
    return jwt.encode(to_encode, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token_claims(token: str) -> Optional[dict]:
    validate_auth_configuration()
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except PyJWTError:
        return None


def decode_token(token: str) -> Optional[str]:
    payload = decode_token_claims(token)
    return payload.get("sub") if payload else None


# iat is whole seconds while password_changed_at keeps microseconds, so the
# token PATCH /me hands back right after the change can carry an iat up to a
# second "before" the change. Without this slack it would be refused at once.
PASSWORD_CHANGE_CLOCK_SLACK_SECONDS = 1


def token_issued_after_password_change(user: User, token: str) -> bool:
    """False when the login token was made before the user's last password change.

    auth_subject stays the same across a password change (API keys and PayPal
    orders are tied to it), so without this check a stolen token kept working
    for its full 7 days after the owner changed the password. Users who never
    changed their password (password_changed_at is NULL) keep all tokens,
    including old ones without iat, so shipping this logs nobody out.
    """
    changed_at = getattr(user, "password_changed_at", None)
    if changed_at is None:
        return True
    payload = decode_token_claims(token) or {}
    iat = payload.get("iat")
    # bool is an int subclass; a forged-looking True/False iat is not a time.
    if not isinstance(iat, (int, float)) or isinstance(iat, bool):
        return False
    return iat + PASSWORD_CHANGE_CLOCK_SLACK_SECONDS >= as_utc(changed_at).timestamp()


# last_used_at is only shown to people as "last used"; minute precision is
# plenty, and skipping the write keeps most API-key requests read-only.
LAST_USED_WRITE_INTERVAL = timedelta(seconds=60)


def _touch_last_used(db: Session, api_key) -> None:
    """Save api_key.last_used_at, at most once a minute, never failing the request.

    The commit takes SQLite's write lock. When an analysis or brief holds that
    lock past busy_timeout (5 s) the commit raises, and that used to turn a
    valid API-key request into a 500 over a timestamp.
    """
    now = datetime.utcnow()
    last = api_key.last_used_at
    if last is not None and now - last < LAST_USED_WRITE_INTERVAL:
        return
    key_id = api_key.id  # read now: after a rollback the row is expired
    api_key.last_used_at = now
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Could not save last_used_at for API key %s", key_id, exc_info=True)


def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Return current user if valid token or API key, else None. Use for optional auth."""
    if not credentials or not credentials.credentials:
        return None
    
    token = credentials.credentials
    
    # Check if it's an API key (starts with "fd_live_")
    if token.startswith(API_KEY_PREFIX):
        from models.db_models import ApiKey
        
        key_hash = ApiKey.hash_key(token)
        api_key = db.query(ApiKey).filter(ApiKey.key_hash == key_hash).first()
        
        if not api_key:
            return None
        
        # Check if key is active
        if not api_key.is_active:
            return None
        
        # Check if key has expired (using naive UTC datetime to match db_models)
        if api_key.expires_at and api_key.expires_at < datetime.utcnow():
            return None
        
        user = db.query(User).filter(User.id == api_key.user_id).first()
        if not user or not api_key.user_subject or api_key.user_subject != user.auth_subject:
            return None
        _touch_last_used(db, api_key)

        # Return the user associated with this API key
        return user
    
    # Otherwise, treat as JWT token
    sub = decode_token(token)
    if not sub:
        return None
    user = db.query(User).filter(User.auth_subject == sub).first()
    if not user or not token_issued_after_password_change(user, token):
        return None
    return user


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    db: Session = Depends(get_db),
) -> User:
    """Return current user or raise 401. Use for protected endpoints."""
    user = get_current_user_optional(credentials, db)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def get_current_admin_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Return current user if admin, else raise 403. Use for admin-only endpoints."""
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return current_user


API_KEY_PREFIX = "fd_live_"
SESSION_REQUIRED_MESSAGE = (
    "This action needs a signed-in session. API keys cannot be used to manage "
    "API keys, the account, or admin account changes."
)



def reject_api_key(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
) -> None:
    """Refuse the request with 403 when it was made with an API key.

    A leaked key must not be able to outlive its own revocation: with plain
    get_current_user, key A could mint key B (or switch an old key back on),
    so revoking A left the holder in. It could also wipe a Google-only
    account, which has no password to re-check. Routes that change who can
    get in (keys, the account, admin grants and deletions) need a login JWT.
    Admin routes add this as a route-level dependency so they keep
    get_current_admin_user as a direct dependency, which api_docs and the
    admin route tests look for.
    """
    if credentials and credentials.credentials and credentials.credentials.startswith(API_KEY_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=SESSION_REQUIRED_MESSAGE,
        )


def get_current_user_session_only(
    _no_api_key: None = Depends(reject_api_key),
    current_user: User = Depends(get_current_user),
) -> User:
    """Like get_current_user, but API keys get 403. The key check runs first,
    so a refused key does not even get its last_used_at bumped. Built on
    get_current_user so test overrides of it still apply."""
    return current_user
