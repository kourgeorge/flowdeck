"""Ticker subscription CRUD. Routers delegate all DB access here."""

from collections.abc import Iterable
from typing import List, Optional

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.db_models import Subscription

# Briefs and the free morning watchlist job fetch provider data for every
# subscribed ticker, so an unbounded watchlist turned one flat-priced brief
# into thousands of provider calls (one user had 1,500 rows).
MAX_SUBSCRIPTIONS_PER_USER = 20

SUBSCRIPTION_LIMIT_MESSAGE = (
    f"You can follow up to {MAX_SUBSCRIPTIONS_PER_USER} stocks. "
    "Remove one to add another."
)


class SubscriptionLimitError(Exception):
    """Adding the ticker would take the user past MAX_SUBSCRIPTIONS_PER_USER."""

    def __init__(self, message: str = SUBSCRIPTION_LIMIT_MESSAGE):
        super().__init__(message)
        self.message = message


def _lock_user(db: Session, user_id: int) -> None:
    # POST /api/subscriptions is a sync route on the thread pool, so parallel
    # follows all read the same count and each insert passed the limit (18
    # followed + 10 parallel tickers left 28 rows). A real write takes SQLite's
    # writer lock and locks the user row on PostgreSQL, making the count and
    # the insert one step per user; FOR UPDATE alone is ignored by SQLite.
    db.execute(text("UPDATE users SET id=id WHERE id=:id"), {"id": user_id})


def count_for_user(db: Session, user_id: int) -> int:
    return db.query(Subscription).filter(Subscription.user_id == user_id).count()


def list_for_user(db: Session, user_id: int) -> List[Subscription]:
    """List all subscriptions for the user."""
    return db.query(Subscription).filter(Subscription.user_id == user_id).all()


def subscriptions_for_user(user_id: int, db: Session) -> List[Subscription]:
    """The user's subscriptions ordered by ticker.

    Shared by the daily brief's ticker list (digest_service) and the chat's
    portfolio tools (ChatUserStore) so both see the same rows in the same order.
    """
    return (
        db.query(Subscription)
        .filter(Subscription.user_id == user_id)
        .order_by(Subscription.ticker)
        .all()
    )


def subscribe(
    db: Session,
    user_id: int,
    ticker: str,
    email_updates: bool = True,
) -> tuple[Subscription, bool]:
    """
    Subscribe to a ticker. Returns (subscription, created).
    If already subscribed, returns existing subscription and created=False.
    """
    ticker_upper = ticker.strip().upper()
    existing = (
        db.query(Subscription)
        .filter(Subscription.user_id == user_id, Subscription.ticker == ticker_upper)
        .first()
    )
    if existing:
        return existing, False
    # Checked after the existing-row lookup so re-subscribing to a followed
    # ticker still answers normally at (or above) the limit. Users who were
    # already over it before the limit existed keep their rows.
    _lock_user(db, user_id)
    if count_for_user(db, user_id) >= MAX_SUBSCRIPTIONS_PER_USER:
        # Release the user lock now rather than when the request's session closes.
        db.rollback()
        raise SubscriptionLimitError()
    sub = Subscription(
        user_id=user_id,
        ticker=ticker_upper,
        email_updates=email_updates,
    )
    db.add(sub)
    try:
        db.commit()
    except IntegrityError:
        # A double-click or a second tab can pass the existence check above at
        # the same time; uq_subscription_user_ticker then rejects the loser's
        # insert. That request should see the winner's row, not a 500.
        db.rollback()
        existing = get_by_ticker_for_user(db, user_id, ticker_upper)
        if existing is None:
            raise
        return existing, False
    db.refresh(sub)
    return sub, True


def subscribe_many(
    db: Session,
    user_id: int,
    tickers: Iterable[str],
    email_updates: bool = True,
) -> list[Subscription]:
    """
    Subscribe a user to many tickers in one transaction.

    Existing subscriptions are preserved and not duplicated.
    Returns only the newly created subscriptions.
    """
    normalized_tickers = []
    seen = set()
    for ticker in tickers:
        ticker_upper = ticker.strip().upper()
        if not ticker_upper or ticker_upper in seen:
            continue
        seen.add(ticker_upper)
        normalized_tickers.append(ticker_upper)

    if not normalized_tickers:
        return []

    existing_tickers = {
        row[0]
        for row in (
            db.query(Subscription.ticker)
            .filter(
                Subscription.user_id == user_id,
                Subscription.ticker.in_(normalized_tickers),
            )
            .all()
        )
    }
    new_subscriptions = [
        Subscription(
            user_id=user_id,
            ticker=ticker,
            email_updates=email_updates,
        )
        for ticker in normalized_tickers
        if ticker not in existing_tickers
    ]
    if not new_subscriptions:
        return []
    # All or nothing: half-adding a batch would leave the user guessing which
    # tickers made it in.
    # The lock is held until the caller commits, so the batch insert stays
    # inside the same per-user step as this count.
    _lock_user(db, user_id)
    if count_for_user(db, user_id) + len(new_subscriptions) > MAX_SUBSCRIPTIONS_PER_USER:
        raise SubscriptionLimitError()

    db.add_all(new_subscriptions)
    return new_subscriptions


def get_by_ticker_for_user(
    db: Session, user_id: int, ticker: str
) -> Optional[Subscription]:
    """Return subscription if user is subscribed to the ticker."""
    ticker_upper = ticker.strip().upper()
    return (
        db.query(Subscription)
        .filter(
            Subscription.user_id == user_id,
            Subscription.ticker == ticker_upper,
        )
        .first()
    )


def update_email_updates(
    db: Session, user_id: int, ticker: str, email_updates: bool
) -> Subscription:
    """Update email_updates for a subscription. Raises ValueError if not found."""
    sub = get_by_ticker_for_user(db, user_id, ticker)
    if not sub:
        raise ValueError("Subscription not found")
    sub.email_updates = email_updates
    db.commit()
    db.refresh(sub)
    return sub


_UNSET = object()


def update_subscription(
    db: Session,
    user_id: int,
    ticker: str,
    email_updates: Optional[bool] = None,
    note=_UNSET,
) -> Subscription:
    """Update only the fields the caller sent. Raises ValueError if not found.

    `note` is left alone unless passed; blank text or None clears it, so a PATCH
    that only toggles email_updates never wipes the user's note.
    """
    sub = get_by_ticker_for_user(db, user_id, ticker)
    if not sub:
        raise ValueError("Subscription not found")
    if email_updates is not None:
        sub.email_updates = email_updates
    if note is not _UNSET:
        cleaned = (note or "").strip()
        sub.note = cleaned or None
    db.commit()
    db.refresh(sub)
    return sub


def unsubscribe(db: Session, user_id: int, ticker: str) -> bool:
    """Remove subscription if it exists. Returns True if removed."""
    sub = get_by_ticker_for_user(db, user_id, ticker)
    if not sub:
        return False
    db.delete(sub)
    db.commit()
    return True
