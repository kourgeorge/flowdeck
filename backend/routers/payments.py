"""PayPal payment endpoints."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from services import paypal_service

router = APIRouter(prefix="/api/payments", tags=["payments"])
logger = logging.getLogger(__name__)

PENDING_DETAIL = "Payment received; your tokens will be added within a few minutes."
# Only used while PayPal still shows the payment unapproved, i.e. not captured,
# so "not charged" is true; once it is approved the 202/200 paths take over.
NOT_CAPTURED_DETAIL = ("We couldn't confirm your payment with PayPal yet. Please wait a moment while we "
                       "retry; you have not been charged until this succeeds.")
NOT_CAPTURED_RETRY_AFTER_SECONDS = 5
# The capture was tried but the re-check failed, so the buyer may be charged:
# never claim "not charged" here.
CONFIRMING_DETAIL = ("We're confirming your payment with PayPal. If it went through, your tokens "
                     "will be added shortly; please wait a moment while we retry.")
# 202, not 503: the success page ends a run of 503s with "you have not been
# charged", which is false once an earlier capture may have gone through.
OUTCOME_PENDING_DETAIL = ("We're still confirming your payment with PayPal. If it went through, your "
                          "tokens will be added within a few minutes.")
NOT_FOUND_DETAIL = "This PayPal payment could not be found. Please start a new purchase."
CREATE_FAILED_DETAIL = "Failed to create payment. Please try again."


class CreatePaymentRequest(BaseModel):
    package_id: str


class CreatePaymentResponse(BaseModel):
    payment_id: str
    approval_url: str


@router.post("/create", response_model=CreatePaymentResponse)
async def create_payment(
    body: CreatePaymentRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a PayPal payment."""
    try:
        import asyncio
        result = await asyncio.to_thread(paypal_service.create_payment, current_user.id, body.package_id, db)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        # The raw error can hold the INSERT INTO payment_orders statement with its
        # values, PayPal connection text or PayPal's error dict, so it goes to the
        # log only and the caller gets a fixed message.
        logger.exception("PayPal create failed for user_id=%s", current_user.id)
        raise HTTPException(status_code=500, detail=CREATE_FAILED_DETAIL)


@router.post("/execute", responses={
    202: {"description": "Paid, but PayPal has not settled the sale yet; tokens are credited "
                         "automatically by reconciliation. Body: {\"status\": \"pending\", \"detail\": ...}"},
    404: {"description": "PayPal has no payment with this id; retrying will not help. The buyer "
                         "should start a new purchase."},
    400: {"description": "The payment does not match the signed-in account, package or amount."},
    503: {"description": "No credit was made; retry /execute after the Retry-After header. Body "
                         "{\"status\": \"retry\"} means PayPal did not apply the capture, so the buyer "
                         "is not charged. {\"status\": \"confirming\"} means the capture was sent but "
                         "could not be checked, so the buyer may be charged and must not pay again."},
})
async def execute_payment(
    payment_id: str = Query(...),
    payer_id: str = Query(..., alias="PayerID"),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Execute PayPal payment and credit tokens."""
    try:
        import asyncio
        result = await asyncio.to_thread(paypal_service.execute_payment, payment_id, payer_id, db, user_id=current_user.id)
        return result
    except paypal_service.PaymentOutcomePendingError:
        logger.warning("PayPal lookup failed for %s after an earlier capture; answering pending", payment_id)
        return JSONResponse(status_code=202, content={"status": "pending", "detail": OUTCOME_PENDING_DETAIL})
    except paypal_service.PaymentPendingError:
        # Not a failure: reconcile_payments credits the order once PayPal settles.
        return JSONResponse(status_code=202, content={"status": "pending", "detail": PENDING_DETAIL})
    except paypal_service.PaymentConfirmationUnknownError:
        # Re-check after the capture failed; a retried /execute (or reconcile)
        # credits it once if PayPal did capture.
        logger.warning("PayPal re-check failed for %s after capture; client should retry", payment_id)
        # "confirming", not "retry": the success page must not tell this buyer
        # "you have not been charged" when its retries run out.
        return JSONResponse(status_code=503, content={"status": "confirming", "detail": CONFIRMING_DETAIL},
                            headers={"Retry-After": str(NOT_CAPTURED_RETRY_AFTER_SECONDS)})
    except paypal_service.PaymentNotCapturedError:
        # reconcile_payments never captures, so the client must retry /execute.
        logger.warning("PayPal capture not applied for %s; client should retry", payment_id)
        return JSONResponse(status_code=503, content={"status": "retry", "detail": NOT_CAPTURED_DETAIL},
                            headers={"Retry-After": str(NOT_CAPTURED_RETRY_AFTER_SECONDS)})
    except paypal_service.PaymentNotFoundError:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("PayPal execute failed for %s", payment_id)
        raise HTTPException(status_code=500, detail="Failed to execute payment. Please contact support.")


@router.get("/packages")
async def get_packages():
    """Get available token packages."""
    return paypal_service.get_packages()

