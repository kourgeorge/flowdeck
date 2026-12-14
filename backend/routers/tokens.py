"""
Token transaction API endpoints.
Provides transaction history, usage statistics, and balance information.
"""

from typing import Any, Dict
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, desc
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from models.db_models import User, Usage
from services import token_service
from services.usage_service import get_user_usage_history

router = APIRouter(prefix="/api/tokens", tags=["Tokens"])


# Schemas

class UsageOut(BaseModel):
    id: int
    amount: int
    balance_after: int
    llm_tokens: Optional[int]
    transaction_type: str
    related_entity_type: Optional[str]
    related_entity_id: Optional[int]
    description: Optional[str]
    created_at: str

    class Config:
        from_attributes = True


class TokenBalanceResponse(BaseModel):
    balance: int
    user_id: int


class UsageResponse(BaseModel):
    transactions: List[UsageOut]
    total: int
    limit: int
    offset: int


class UsageStatsResponse(BaseModel):
    total_spent: int
    total_earned: int
    net_balance_change: int
    by_type: dict  # {transaction_type: amount}
    period_days: int


class TokenUsageBreakdown(BaseModel):
    chat_cost: int
    analysis_cost: int
    digest_cost: int
    purchases: int
    rewards: int
    total_llm_tokens: Optional[int]


class UsageOperationItem(BaseModel):
    kind: str
    title: str
    subject_label: str
    status: str
    platform_tokens: Optional[int]
    llm_tokens: Optional[int]
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    # None when any part was unpriced; then known_cost_usd is the priced part and
    # unknown_cost_calls counts the unpriced calls, so a partial sum never reads as the total.
    cost_usd: Optional[float]
    known_cost_usd: Optional[float] = None
    unknown_cost_calls: Optional[int] = None
    created_at: Optional[str]
    execution_id: Optional[int]
    chat_turn_id: Optional[int]
    chat_session_id: Optional[int]
    chat_turn_count: Optional[int]
    tools_called: Optional[int]


class UsageSummary(BaseModel):
    period_days: int
    total_operations: int
    total_platform_tokens: int
    total_llm_tokens: int
    analysis_count: int
    analysis_platform_tokens: int
    analysis_llm_tokens: int
    chat_count: int
    chat_platform_tokens: int
    chat_llm_tokens: int
    digest_count: int
    digest_platform_tokens: int
    digest_llm_tokens: int


class UsageDailyTrendPoint(BaseModel):
    date: str
    total_platform_tokens: int
    total_llm_tokens: int
    analysis_platform_tokens: int
    chat_platform_tokens: int
    digest_platform_tokens: int
    operation_count: int


class UsageHistoryResponse(BaseModel):
    summary: UsageSummary
    daily_trend: List[UsageDailyTrendPoint]
    items: List[UsageOperationItem]
    returned_operations: int


# Every transaction_type the ledger writes (token_service, chat_turn_service,
# admin_actions, paypal_service, execution_recovery). The transactions filter
# refuses anything else; test_transactions_type_filter.py scans backend/services
# so a new type written there fails the suite until it is added here.
TRANSACTION_TYPES = (
    "initial_balance",
    "analysis_cost",
    "chat_cost",
    "digest_cost",
    "purchase",
    "refund",
    "view_reward",
    "admin_adjustment",
    "chat_reserve",
    "chat_release",
)

# A chat turn writes chat_reserve (hold, negative) and later chat_release (the
# same amount back) around the real chat_cost row. Counting them made one
# 3-token message show as 23 spent and 1020 earned, and an open hold is not a
# payment yet, so both are left out of total_spent / total_earned.
_HOLD_TRANSACTION_TYPES = frozenset({"chat_reserve", "chat_release"})


# Endpoints

@router.get("/balance", response_model=TokenBalanceResponse)
def get_token_balance(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get current token balance for the authenticated user."""
    balance = token_service.get_balance(current_user.id, db)
    return TokenBalanceResponse(balance=balance, user_id=current_user.id)


@router.get("/transactions", response_model=UsageResponse)
def get_usage_transactions(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    transaction_type: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get transaction history for the authenticated user.

    Query parameters:
    - limit: Number of transactions to return (1-100, default 50)
    - offset: Number of transactions to skip (for pagination)
    - transaction_type: Only return rows of this exact type. Allowed values:
      initial_balance, analysis_cost, chat_cost, digest_cost, purchase, refund,
      view_reward, admin_adjustment, chat_reserve, chat_release.
      Any other value gives 422 naming the allowed values.
    """
    # SKILL.md used to show transaction_type=analysis, which no row ever has,
    # so the call answered 200 with total 0 and read as "never charged".
    # An unknown type is refused instead of matched against nothing.
    if transaction_type and transaction_type not in TRANSACTION_TYPES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unknown transaction_type '{transaction_type}'. Allowed values: "
                + ", ".join(TRANSACTION_TYPES)
            ),
        )

    query = db.query(Usage).filter(
        Usage.user_id == current_user.id
    )

    if transaction_type:
        query = query.filter(Usage.transaction_type == transaction_type)
    
    # Get total count
    total = query.count()
    
    # Get paginated results
    transactions = query.order_by(desc(Usage.created_at))\
        .limit(limit)\
        .offset(offset)\
        .all()

    # Convert to response format
    transactions_out = [
        UsageOut(
            id=tx.id,
            amount=tx.amount,
            balance_after=tx.balance_after,
            llm_tokens=tx.llm_tokens,
            transaction_type=tx.transaction_type,
            related_entity_type=tx.related_entity_type,
            related_entity_id=tx.related_entity_id,
            description=tx.description,
            created_at=tx.created_at.isoformat() if tx.created_at else None,
        )
        for tx in transactions
    ]
    
    return UsageResponse(
        transactions=transactions_out,
        total=total,
        limit=limit,
        offset=offset
    )


# A chat turn writes chat_reserve (hold, negative) and later chat_release (the
# same amount back) around the real chat_cost row. Counting them made one
# 3-token message show as 23 spent and 1020 earned, and an open hold is not a
# payment yet, so both are left out of total_spent / total_earned.


@router.get("/usage-stats", response_model=UsageStatsResponse)
def get_usage_statistics(
    days: int = Query(30, ge=1, le=365, description="Number of days to analyze"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get token usage statistics for the authenticated user.
    
    Query parameters:
    - days: Number of days to analyze (1-365, default 30)
    """
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
    
    # Get transactions in the period
    transactions = db.query(Usage).filter(
        Usage.user_id == current_user.id,
        Usage.created_at >= cutoff_date
    ).all()
    
    # Calculate statistics. "Spent" means what the user really paid, so chat
    # holds are left out and refunds give spending back rather than counting
    # as earnings.
    counted = [tx for tx in transactions if tx.transaction_type not in _HOLD_TRANSACTION_TYPES]
    refunded = sum(tx.amount for tx in counted if tx.transaction_type == "refund")
    gross_spent = sum(abs(tx.amount) for tx in counted
                      if tx.amount < 0 and tx.transaction_type != "refund")
    total_spent = max(0, gross_spent - refunded)
    total_earned = sum(tx.amount for tx in counted
                       if tx.amount > 0 and tx.transaction_type != "refund")
    net_balance_change = sum(tx.amount for tx in transactions)
    
    # Group by transaction type
    by_type = {}
    for tx in transactions:
        tx_type = tx.transaction_type
        if tx_type not in by_type:
            by_type[tx_type] = 0
        by_type[tx_type] += tx.amount
    
    return UsageStatsResponse(
        total_spent=total_spent,
        total_earned=total_earned,
        net_balance_change=net_balance_change,
        by_type=by_type,
        period_days=days
    )


@router.get("/usage-breakdown", response_model=TokenUsageBreakdown)
def get_usage_breakdown(
    days: int = Query(30, ge=1, le=365),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get detailed breakdown of token usage by category.
    
    Query parameters:
    - days: Number of days to analyze (1-365, default 30)
    """
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
    
    # Aggregate by transaction type
    results = db.query(
        Usage.transaction_type,
        func.sum(Usage.amount).label('total_amount'),
        func.sum(Usage.llm_tokens).label('total_llm_tokens')
    ).filter(
        Usage.user_id == current_user.id,
        Usage.created_at >= cutoff_date
    ).group_by(
        Usage.transaction_type
    ).all()
    
    # Build breakdown
    breakdown = {
        "chat_cost": 0,
        "analysis_cost": 0,
        "digest_cost": 0,
        "purchases": 0,
        "rewards": 0,
        "total_llm_tokens": 0,
    }
    
    for tx_type, total_amount, total_llm in results:
        # Analysis and digest runs record llm_tokens too, so the total must
        # sum every type; counting only chat under-reported real LLM usage.
        breakdown["total_llm_tokens"] += total_llm or 0
        if tx_type == "chat_cost":
            breakdown["chat_cost"] = abs(total_amount or 0)
        elif tx_type == "analysis_cost":
            breakdown["analysis_cost"] = abs(total_amount or 0)
        elif tx_type == "digest_cost":
            breakdown["digest_cost"] = abs(total_amount or 0)
        elif tx_type == "purchase":
            breakdown["purchases"] = total_amount or 0
        elif tx_type == "view_reward":
            breakdown["rewards"] = total_amount or 0

    # A failed run is refunded with a separate "refund" row, so without this a
    # refunded analysis still showed as spent here while the balance and
    # usage-stats said otherwise. Refunds are linked to their charge by the
    # execution id (as in me_service.get_user_stats), not by Execution rows,
    # because refund_for_execution deletes the Execution after refunding it.
    refunds = db.query(
        Usage.related_entity_id,
        func.sum(Usage.amount),
    ).filter(
        Usage.user_id == current_user.id,
        Usage.transaction_type == "refund",
        Usage.related_entity_type == "execution",
        Usage.related_entity_id.isnot(None),
        Usage.created_at >= cutoff_date,
    ).group_by(Usage.related_entity_id).all()
    if refunds:
        refund_by_execution = {ex_id: amount or 0 for ex_id, amount in refunds}
        # The charge may sit before the window; look it up without a date filter.
        charges = db.query(Usage.related_entity_id, Usage.transaction_type).filter(
            Usage.user_id == current_user.id,
            Usage.transaction_type.in_(("analysis_cost", "digest_cost")),
            Usage.related_entity_type == "execution",
            Usage.related_entity_id.in_(list(refund_by_execution)),
        ).distinct().all()
        for ex_id, charge_type in charges:
            breakdown[charge_type] -= abs(refund_by_execution[ex_id])
        # A refund whose charge fell before the window would otherwise push
        # the in-window cost below zero.
        breakdown["analysis_cost"] = max(0, breakdown["analysis_cost"])
        breakdown["digest_cost"] = max(0, breakdown["digest_cost"])

    return TokenUsageBreakdown(**breakdown)


@router.get("/usage-history", response_model=UsageHistoryResponse)
def get_usage_history(
    days: int = Query(90, ge=1, le=365),
    limit: int = Query(200, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Return exact per-operation token usage for the authenticated user.

    Includes:
    - analysis executions
    - chat turns
    - digest operations
    """
    payload: Dict[str, Any] = get_user_usage_history(
        db,
        current_user.id,
        days=days,
        limit=limit,
    )
    return UsageHistoryResponse(**payload)

# Made with Bob
