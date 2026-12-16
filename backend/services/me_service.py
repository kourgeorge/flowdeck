"""Current user profile and stats. Routers delegate DB access here."""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func as sqla_func
from sqlalchemy.orm import Session

from auth import PASSWORD_TOO_LONG_MESSAGE, hash_password, password_too_long
from models.db_models import User, Execution, ReportView, Subscription, Usage
from services import user_profile_service
from services.auth_service import check_password_limited


def get_profile(user: User, token_balance: int) -> dict:
    """Build profile dict for MeResponse from User and balance."""
    return {
        "user_id": user.id,
        "email": user.email,
        "name": getattr(user, "name", None) or None,
        "token_balance": token_balance,
        "is_admin": getattr(user, "is_admin", False),
        "has_password": user.hashed_password is not None,
        "has_completed_investor_profile": user_profile_service.is_profile_complete(
            getattr(user, "profile", None)
        ),
    }


def get_user_by_id(db: Session, user_id: int) -> Optional[User]:
    """Return user by id or None."""
    return db.query(User).filter(User.id == user_id).first()


def update_profile(
    db: Session,
    user_id: int,
    *,
    name: Optional[str] = None,
    current_password: Optional[str] = None,
    new_password: Optional[str] = None,
    ip: Optional[str] = None,
) -> User:
    """
    Update name and/or password. Validates current password if new_password provided.
    Returns updated user. Raises ValueError with message on validation failure,
    or PasswordTriesLocked when the email or IP has too many wrong passwords.
    """
    user = get_user_by_id(db, user_id)
    if not user:
        raise ValueError("User not found")
    if new_password is not None:
        if not current_password:
            raise ValueError("Current password is required to set a new password")
        # A Google-only account has nothing to guess, so it isn't counted.
        if not user.hashed_password or not check_password_limited(user, current_password, ip):
            raise ValueError("Current password is incorrect")
        if len(new_password) < 6:
            raise ValueError("New password must be at least 6 characters")
        if password_too_long(new_password):
            raise ValueError(PASSWORD_TOO_LONG_MESSAGE)
        user.hashed_password = hash_password(new_password)
        # Signs out every login token made before now; the caller hands the
        # changing session a fresh one. Naive UTC like the other columns.
        user.password_changed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    if name is not None:
        user.name = (name or "").strip() or None
    db.commit()
    db.refresh(user)
    return user


def get_user_stats(db: Session, user_id: int) -> dict:
    """Return usage stats for the user (analyses_created, tokens_spent, etc.)."""
    # Digests are Executions too, but they are not analyses the user asked for.
    analyses_created = (
        db.query(sqla_func.count(Execution.id))
        .filter(
            Execution.creator_id == user_id,
            Execution.execution_type == "ticker",
        )
        .scalar() or 0
    )
    # Read real spend from the ledger: a fixed price per run over-counts free
    # admin runs and failed runs that were refunded. Refunds are matched by the
    # charged execution id (not Execution rows), because refund_for_execution
    # deletes the Execution after refunding it.
    charged_execution_ids = (
        db.query(Usage.related_entity_id)
        .filter(
            Usage.user_id == user_id,
            Usage.transaction_type == "analysis_cost",
            Usage.related_entity_type == "execution",
        )
    )
    analysis_charges = (
        db.query(sqla_func.coalesce(sqla_func.sum(Usage.amount), 0))
        .filter(Usage.user_id == user_id, Usage.transaction_type == "analysis_cost")
        .scalar() or 0
    )
    analysis_refunds = (
        db.query(sqla_func.coalesce(sqla_func.sum(Usage.amount), 0))
        .filter(
            Usage.user_id == user_id,
            Usage.transaction_type == "refund",
            Usage.related_entity_type == "execution",
            Usage.related_entity_id.in_(charged_execution_ids),
        )
        .scalar() or 0
    )
    # Charges are stored negative and refunds positive.
    tokens_spent_on_analyses = max(0, -(int(analysis_charges) + int(analysis_refunds)))
    tokens_earned = (
        db.query(sqla_func.coalesce(sqla_func.sum(Execution.earned_tokens), 0))
        .filter(Execution.creator_id == user_id)
        .scalar() or 0
    )
    reports_viewed = (
        db.query(sqla_func.count(ReportView.id))
        .filter(ReportView.viewer_id == user_id)
        .scalar() or 0
    )
    unique_tickers = (
        db.query(sqla_func.count(sqla_func.distinct(Execution.subject_id)))
        .filter(
            Execution.creator_id == user_id,
            Execution.execution_type == "ticker",
        )
        .scalar() or 0
    )
    subscriptions_count = (
        db.query(sqla_func.count(Subscription.id))
        .filter(Subscription.user_id == user_id)
        .scalar() or 0
    )
    user = get_user_by_id(db, user_id)
    member_since = getattr(user, "created_at", None) if user else None
    member_since_str = member_since.strftime("%Y-%m-%d") if member_since else ""

    return {
        "analyses_created": int(analyses_created),
        "tokens_spent_on_analyses": tokens_spent_on_analyses,
        "tokens_earned_from_views": int(tokens_earned),
        "reports_viewed": int(reports_viewed),
        "unique_tickers_analyzed": int(unique_tickers),
        "subscriptions_count": int(subscriptions_count),
        "member_since": member_since_str,
    }
