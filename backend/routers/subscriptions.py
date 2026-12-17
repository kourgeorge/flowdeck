"""Ticker subscription endpoints."""

from fastapi import APIRouter, Depends, HTTPException, status
from typing import Optional

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from api_docs import is_valid_ticker
from auth import get_current_user
from database import get_db
from models.db_models import User
from services.email_service import notify_admin_new_subscription, send_subscription_confirmation
from services import subscription_service

router = APIRouter(prefix="/api/subscriptions", tags=["Subscriptions"])

TICKER_REQUIRED = "Ticker is required"
INVALID_TICKER = "Invalid ticker symbol"

# Errors subscribe() raises itself; FastAPI only documents its own 422 for a
# malformed body, so without these the public spec hides the 20-stock limit (T-417).
SUBSCRIBE_RESPONSES = {
    400: {
        "description": f"`{TICKER_REQUIRED}` (blank ticker) or `{INVALID_TICKER}`.",
        "content": {"application/json": {"example": {"detail": INVALID_TICKER}}},
    },
    409: {
        "description": (
            f"Already following {subscription_service.MAX_SUBSCRIPTIONS_PER_USER} stocks; nothing "
            "is added. Re-subscribing to a ticker you already follow still answers 201."
        ),
        "content": {"application/json": {"example": {"detail": subscription_service.SUBSCRIPTION_LIMIT_MESSAGE}}},
    },
}


class SubscribeRequest(BaseModel):
    ticker: str
    email_updates: bool = True


class SubscriptionResponse(BaseModel):
    id: int
    ticker: str
    email_updates: bool
    note: Optional[str] = None
    created_at: str


NOTE_MAX_LENGTH = 500


class PatchSubscriptionRequest(BaseModel):
    email_updates: Optional[bool] = None
    # Private "why I hold this" text. Omit to keep it; "" or null clears it.
    note: Optional[str] = Field(default=None, max_length=NOTE_MAX_LENGTH)


class SubscriptionsListResponse(BaseModel):
    subscriptions: list[SubscriptionResponse]


def _sub_to_response(s) -> SubscriptionResponse:
    return SubscriptionResponse(
        id=s.id,
        ticker=s.ticker,
        email_updates=getattr(s, "email_updates", True),
        note=getattr(s, "note", None),
        created_at=s.created_at.isoformat(),
    )


@router.get("", response_model=SubscriptionsListResponse)
def list_subscriptions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all tickers the current user is subscribed to."""
    rows = subscription_service.list_for_user(db, current_user.id)
    return SubscriptionsListResponse(
        subscriptions=[_sub_to_response(s) for s in rows]
    )


@router.post(
    "",
    response_model=SubscriptionResponse,
    status_code=status.HTTP_201_CREATED,
    responses=SUBSCRIBE_RESPONSES,
)
def subscribe(
    req: SubscribeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Subscribe to a ticker."""
    ticker = (req.ticker or "").strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail=TICKER_REQUIRED)
    # Shared rule with POST /api/analyses/start. SQLite does not enforce String(32),
    # and the stored value later goes into digests, watchlist emails and the
    # admin notification, so junk must be stopped here.
    if not is_valid_ticker(ticker):
        raise HTTPException(status_code=400, detail=INVALID_TICKER)
    try:
        sub, created = subscription_service.subscribe(
            db, current_user.id, ticker, email_updates=req.email_updates
        )
    except subscription_service.SubscriptionLimitError as exc:
        raise HTTPException(status_code=409, detail=exc.message)
    if created:
        try:
            notify_admin_new_subscription(
                user_email=current_user.email or "(no email)",
                ticker=ticker,
            )
        except Exception:
            pass
        try:
            if current_user.email:
                send_subscription_confirmation(user_email=current_user.email, ticker=ticker)
        except Exception:
            pass
    return _sub_to_response(sub)


@router.patch("/{ticker}", response_model=SubscriptionResponse)
def update_subscription(
    ticker: str,
    req: PatchSubscriptionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update email_updates and/or the private note. Fields left out are kept."""
    changes = {}
    if req.email_updates is not None:
        changes["email_updates"] = req.email_updates
    # model_fields_set tells "note left out" apart from "note: null", which clears it.
    if "note" in req.model_fields_set:
        changes["note"] = req.note
    try:
        sub = subscription_service.update_subscription(
            db, current_user.id, ticker, **changes
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="Subscription not found")
    return _sub_to_response(sub)


@router.delete("/{ticker}", status_code=status.HTTP_204_NO_CONTENT)
def unsubscribe(
    ticker: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Unsubscribe from a ticker."""
    subscription_service.unsubscribe(db, current_user.id, ticker)
