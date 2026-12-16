"""Current user profile and stats (/api/me)."""

from datetime import date, datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from auth import (
    create_access_token,
    get_current_admin_user,
    get_current_user,
    get_current_user_session_only,
    reject_api_key,
)
from database import get_db
from services import login_limiter, token_service
from services import me_service
from services.auth_service import PasswordTriesLocked
from services.rate_window import client_ip
from services import user_profile_service

router = APIRouter(prefix="/api", tags=["Account"])


class UserStatsResponse(BaseModel):
    analyses_created: int
    tokens_spent_on_analyses: int
    tokens_earned_from_views: int
    reports_viewed: int
    unique_tickers_analyzed: int
    subscriptions_count: int
    member_since: str


class MeResponse(BaseModel):
    user_id: int
    email: str
    name: Optional[str] = None
    token_balance: int
    is_admin: bool = False
    has_password: bool = True
    has_completed_investor_profile: bool = False
    # Prices come from token_service so the run buttons can show what a run will
    # cost before the click; before this, users only learned the price from a 402.
    analysis_cost: int = token_service.COST_PER_ANALYSIS
    brief_cost: int = token_service.COST_PER_DIGEST


class UpdateMeResponse(MeResponse):
    # Set only after a password change: the change refuses every login token
    # made before it, including the one this request came with.
    access_token: Optional[str] = None


class InvestorProfileResponse(BaseModel):
    user_id: int
    date_of_birth: Optional[date] = None
    persona_type: Optional[str] = None
    experience_level: Optional[str] = None
    risk_tolerance: Optional[str] = None
    time_horizon: Optional[str] = None
    primary_goal: Optional[str] = None
    goals: list[str] = []
    constraints: list[str] = []
    preferred_style: Optional[str] = None
    ai_memory_text: Optional[str] = None
    has_completed_investor_profile: bool = False
    onboarding_completed_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class UpdateProfileRequest(BaseModel):
    name: Optional[str] = None
    current_password: Optional[str] = None
    new_password: Optional[str] = None


class UpdateInvestorProfileRequest(BaseModel):
    date_of_birth: Optional[date] = None
    persona_type: Optional[str] = None
    experience_level: Optional[str] = None
    risk_tolerance: Optional[str] = None
    time_horizon: Optional[str] = None
    primary_goal: Optional[str] = None
    goals: Optional[list[str]] = None
    constraints: Optional[list[str]] = None
    preferred_style: Optional[str] = None
    ai_memory_text: Optional[str] = None


class TopUpRequest(BaseModel):
    amount: int


@router.get("/me", response_model=MeResponse)
async def get_me(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Return current user profile and token balance."""
    balance = token_service.get_balance(current_user.id, db)
    profile = me_service.get_profile(current_user, balance)
    return MeResponse(**profile)


UPDATE_ME_RESPONSES = {
    429: {
        "description": "Too many wrong passwords for this email (10, shared with login) or from this "
        "address (30) in 15 minutes. Wait the number of seconds in the Retry-After header.",
        "content": {"application/json": {"example": {"detail": login_limiter.LOCKED_MESSAGE}}},
        "headers": {"Retry-After": {"description": "Seconds to wait before trying again.", "schema": {"type": "integer"}}},
    },
}


@router.patch("/me", response_model=UpdateMeResponse, responses=UPDATE_ME_RESPONSES)
async def update_me(
    body: UpdateProfileRequest,
    current_user=Depends(get_current_user_session_only),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """Update name and/or password. If new_password is provided, current_password is required.
    Wrong current passwords count toward the login limit (429 with Retry-After)."""
    try:
        user = me_service.update_profile(
            db,
            current_user.id,
            name=body.name,
            current_password=body.current_password,
            new_password=body.new_password,
            ip=client_ip(request) if request is not None else None,
        )
    except PasswordTriesLocked as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=e.detail,
            headers={"Retry-After": str(e.retry_after)},
        )
    except ValueError as e:
        msg = str(e)
        if msg == "User not found":
            raise HTTPException(status_code=404, detail=msg)
        raise HTTPException(status_code=400, detail=msg)
    balance = token_service.get_balance(user.id, db)
    profile = me_service.get_profile(user, balance)
    access_token = create_access_token(user.auth_subject) if body.new_password is not None else None
    return UpdateMeResponse(**profile, access_token=access_token)


@router.get("/me/investor-profile", response_model=InvestorProfileResponse)
async def get_investor_profile(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the current user's structured investor profile and editable AI memory."""
    profile = user_profile_service.get_profile(db, current_user.id)
    db.commit()
    return InvestorProfileResponse(**user_profile_service.serialize_profile(profile))


@router.patch("/me/investor-profile", response_model=InvestorProfileResponse)
async def update_investor_profile(
    body: UpdateInvestorProfileRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update the current user's structured investor profile and editable AI memory."""
    try:
        profile = user_profile_service.update_profile(
            db,
            current_user.id,
            **body.model_dump(exclude_unset=True),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return InvestorProfileResponse(**user_profile_service.serialize_profile(profile))


@router.get("/me/stats", response_model=UserStatsResponse)
async def get_me_stats(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Return usage statistics for the current user."""
    stats = me_service.get_user_stats(db, current_user.id)
    return UserStatsResponse(**stats)


@router.post("/tokens/top-up", dependencies=[Depends(reject_api_key)])
async def top_up_tokens(
    body: TopUpRequest,
    current_user=Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    """Add tokens to a user's balance (admin only). Use positive amount for credit."""
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    token_service.top_up(current_user.id, body.amount, db)
    return {"token_balance": token_service.get_balance(current_user.id, db)}
