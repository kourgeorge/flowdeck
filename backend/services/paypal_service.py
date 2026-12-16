"""Durable PayPal capture verification and idempotent token settlement."""

import os
from decimal import Decimal
from datetime import datetime, timedelta
from models.db_models import PaymentOrder, User
from sqlalchemy.exc import IntegrityError
import logging
import paypalrestsdk
import requests
from paypalrestsdk import exceptions as paypal_exceptions
from sqlalchemy.orm import Session
from services import token_service
from config import get_frontend_url

# Get PayPal configuration
PAYPAL_MODE = os.environ.get("PAYPAL_MODE", "sandbox")
PAYPAL_CLIENT_ID = os.environ.get("PAYPAL_CLIENT_ID")
PAYPAL_CLIENT_SECRET = os.environ.get("PAYPAL_CLIENT_SECRET")

# Check if PayPal is configured
if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
    print("WARNING: PayPal credentials not configured. Set PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET in .env")

def _read_timeout_seconds() -> float:
    raw = os.environ.get("PAYPAL_TIMEOUT_SECONDS")
    try:
        value = float(raw) if raw else 30.0
    except ValueError:
        value = 30.0
    return value if value > 0 else 30.0


PAYPAL_TIMEOUT = (10.0, _read_timeout_seconds())  # (connect, read) seconds


class _TimeoutApi(paypalrestsdk.Api):
    """paypalrestsdk 1.13.1 calls requests.request with no timeout at all.

    A PayPal that accepts the connection but never answers would then hang
    checkout forever, and since reconcile_payments runs with max_instances=1
    one stuck lookup blocks every later reconcile run until a restart. Every
    SDK request (token fetch included) goes through http_call, so this is the
    one place that covers them all. A timeout here raises requests' Timeout,
    which _capture_outcome_unknown already treats as "outcome unknown".
    """

    def http_call(self, url, method, **kwargs):
        kwargs.setdefault("timeout", PAYPAL_TIMEOUT)
        return super().http_call(url, method, **kwargs)


# Make it the SDK default so Payment.find / create / execute all use it.
paypalrestsdk.api.__api__ = _TimeoutApi({
    "mode": PAYPAL_MODE,
    "client_id": PAYPAL_CLIENT_ID,
    "client_secret": PAYPAL_CLIENT_SECRET
})

# Token packages
TOKEN_PACKAGES = {
    "starter": {"tokens": 500, "price": "5.00", "name": "Starter Pack"},
    "popular": {"tokens": 1000, "price": "9.00", "name": "Popular Pack"},
    "best_value": {"tokens": 2500, "price": "20.00", "name": "Best Value Pack"},
}


class PaymentPendingError(Exception):
    """The buyer paid (or may have paid) but PayPal has not settled the sale yet.

    Kept apart from ValueError, which means a real mismatch: a sale held for
    PayPal fraud review or an eCheck clears on its own minutes later, and
    reconcile_payments credits it then. Telling that buyer "failed" invites
    support tickets, disputes and a second purchase.
    """


class PaymentNotCapturedError(Exception):
    """The capture call failed and PayPal still shows the payment unapproved.

    The buyer has not been charged and reconcile_payments never captures on
    its own, so the client must retry /execute rather than wait.
    """


class PaymentConfirmationUnknownError(PaymentNotCapturedError):
    """The capture was tried but the re-check lookup failed (timeout, PayPal 5xx).

    The buyer may already be charged, so the router must not say "not charged".
    Retrying /execute is still safe: its first lookup sees an approved payment
    and credits it once, and reconcile_payments credits it otherwise.
    """


class PaymentOutcomePendingError(PaymentPendingError):
    """A lookup failed and an earlier /execute already sent the capture.

    The success page retries a 503 only a few times and then tells the buyer
    "you have not been charged, try the purchase again". After a capture whose
    outcome is unknown that may be false, so this answers "pending" instead
    and leaves the credit to reconcile_payments (or a later /execute).
    """


class PaymentNotFoundError(ValueError):
    """PayPal answered 404 for the payment id; retrying will not change that."""


def _find_payment(payment_id: str, *, after_capture: bool = False, executed: bool = False,
                  capture_tried_before: bool = False):
    """Payment.find, sorted the same way as the capture call (T-328).

    A lookup timeout or PayPal 5xx used to fall through to the router's
    catch-all 500 "contact support", which the success page never retries: a
    buyer whose first lookup timed out could not finish, and one whose capture
    went through but whose re-check timed out was told it failed and might pay
    again. A clear 4xx (not found, bad request) is a real refusal, not a reason
    to retry.
    """
    try:
        return paypalrestsdk.Payment.find(payment_id)
    except Exception as exc:
        if _capture_outcome_unknown(exc):
            logging.getLogger(__name__).warning(
                "PayPal lookup for %s raised %s (%s capture)", payment_id, type(exc).__name__,
                "after" if after_capture else "before")
            if executed:
                # PayPal accepted the capture; only the re-check failed, so the
                # buyer is charged and reconcile_payments credits it.
                raise PaymentPendingError("Capture accepted; confirmation pending") from exc
            if capture_tried_before:
                # A retried /execute: an earlier call's capture may have gone
                # through, so "not charged" could be false here.
                raise PaymentOutcomePendingError("Earlier capture may have gone through; "
                                                 "reconciliation will credit it") from exc
            if after_capture:
                raise PaymentConfirmationUnknownError("Could not re-check the capture; retry /execute") from exc
            raise PaymentNotCapturedError("Could not look up the payment at PayPal; retry /execute") from exc
        if isinstance(exc, paypal_exceptions.ResourceNotFound):
            raise PaymentNotFoundError("Payment not found at PayPal") from exc
        if isinstance(exc, paypal_exceptions.ClientError):
            # Fixed text: the SDK's message can carry PayPal's raw response body.
            raise ValueError("PayPal refused the payment lookup") from exc
        raise


def _capture_outcome_unknown(exc: Exception) -> bool:
    """True when PayPal may or may not have seen the capture call.

    paypalrestsdk raises for every HTTP error except 400, so a clear refusal
    (401 bad credentials, 422 PAYMENT_ALREADY_DONE / INSTRUMENT_DECLINED, ...)
    arrives as an exception too; that one is a real failure, not a reason to
    ask the buyer to retry. Its ClientError subclasses cover all 4xx answers.
    """
    if isinstance(exc, paypal_exceptions.ClientError):
        return False
    return isinstance(exc, (paypal_exceptions.ConnectionError,  # incl. ServerError (5xx)
                            requests.exceptions.Timeout,
                            requests.exceptions.ConnectionError,
                            TimeoutError,  # also socket.timeout
                            ConnectionError))


def create_payment(user_id: int, package_id: str, db: Session) -> dict:
    """Create a PayPal payment and return approval URL."""
    # Check if PayPal is configured
    if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
        raise ValueError(
            "PayPal is not configured. Please set PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET "
            "in your .env file. See docs/PAYPAL_SETUP_GUIDE.md for instructions."
        )
    
    if package_id not in TOKEN_PACKAGES:
        raise ValueError(f"Invalid package: {package_id}")
    
    package = TOKEN_PACKAGES[package_id]
    frontend_url = get_frontend_url()
    
    payment = paypalrestsdk.Payment({
        "intent": "sale",
        "payer": {"payment_method": "paypal"},
        "redirect_urls": {
            "return_url": f"{frontend_url}/payment/success",
            "cancel_url": f"{frontend_url}/payment/cancel"
        },
        "transactions": [{
            "item_list": {
                "items": [{
                    "name": f"{package['name']} - {package['tokens']} Tokens",
                    "sku": package_id,
                    "price": package["price"],
                    "currency": "USD",
                    "quantity": 1
                }]
            },
            "amount": {
                "total": package["price"],
                "currency": "USD"
            },
            "description": f"Purchase {package['tokens']} tokens for Flowdeck",
            "custom": f"{db.get(User, user_id).auth_subject}:{package_id}:{package['tokens']}"
        }]
    })
    
    if payment.create():
        # Save the order only once we have a link the buyer can approve;
        # otherwise it would be a dead 'created' row until reconcile expires it.
        for link in payment.links:
            if link.rel == "approval_url":
                db.add(PaymentOrder(payment_id=payment.id, user_id=user_id, package_id=package_id,
                                    tokens=package['tokens'], amount=package['price']))
                db.commit()
                return {
                    "payment_id": payment.id,
                    "approval_url": link.href
                }
        raise Exception("No approval URL found")
    else:
        raise Exception(f"Payment creation failed: {payment.error}")


def _order_from_payment(payment, user_id: int, db: Session):
    user = db.get(User, user_id)
    if not user or len(payment.transactions) != 1:
        raise ValueError("Invalid payment owner or transaction")
    transaction = payment.transactions[0]
    subject, package_id, tokens = transaction.custom.split(":")
    order = db.get(PaymentOrder, payment.id)
    package = ({'tokens': order.tokens, 'price': order.amount}
               if order is not None else TOKEN_PACKAGES.get(package_id))
    if subject != user.auth_subject or not package or int(tokens) != package['tokens']:
        raise ValueError("Payment does not match the signed-in account and package")
    if transaction.amount.currency != 'USD' or Decimal(transaction.amount.total) != Decimal(package['price']):
        raise ValueError("Payment amount does not match package")
    if order is None:
        order = PaymentOrder(payment_id=payment.id, user_id=user_id, package_id=package_id,
                             tokens=package['tokens'], amount=package['price'])
        db.add(order)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            order = db.get(PaymentOrder, payment.id)
    if order.user_id != user_id or order.tokens != package['tokens'] or order.package_id != package_id:
        raise ValueError("Payment order mismatch")
    return order


def _credit_captured_payment(payment, order, db: Session):
    # Approval alone does not prove that the sale has settled.
    sales = [r.sale for r in (getattr(payment.transactions[0], 'related_resources', None) or [])
             if getattr(r, 'sale', None)]
    if payment.state != 'approved' or len(sales) != 1:
        raise ValueError("Payment has not completed; reconciliation will retry")
    if sales[0].state == 'pending':
        # Fraud review / eCheck: the order stays 'created' and only
        # reconcile_payments credits it once PayPal marks the sale completed.
        raise PaymentPendingError("Sale is pending at PayPal; reconciliation will credit it")
    if sales[0].state != 'completed':
        raise ValueError("Payment has not completed; reconciliation will retry")
    if sales[0].amount.currency != order.currency or Decimal(sales[0].amount.total) != Decimal(order.amount):
        raise ValueError("Captured amount does not match order")
    order.status = 'captured'
    db.commit()  # durable recovery point before local credit
    # Sign-up writes no ledger row: the 1000 starting tokens live only in
    # User.token_balance until ensure_user_balance copies them in, and it only
    # does so while the ledger is empty. A purchase that is the user's first
    # row (API-only use, or reconcile for someone who never opened /api/me)
    # would otherwise erase those tokens for good. commit=False keeps both
    # rows in the one commit below.
    token_service.ensure_user_balance(order.user_id, db, commit=False)
    tx = token_service.record_transaction(
        order.user_id, order.tokens, 'purchase', db, commit=False,
        operation_key=f"paypal:{payment.id}",
        metadata={'payment_id': payment.id, 'sale_id': sales[0].id, 'package_id': order.package_id},
        description=f"PayPal purchase: {order.tokens} tokens",
    )
    if tx is None:
        db.rollback()
        raise RuntimeError("Payment captured but credit is pending reconciliation")
    order.status = 'credited'
    order.error_message = None
    db.commit()
    return {'success': True, 'tokens_credited': order.tokens, 'amount': order.amount}


def execute_payment(payment_id: str, payer_id: str, db: Session, *, user_id: int) -> dict:
    """Verify remote settlement and commit one credit, including retry after a crash."""
    # payer_id is stored just before the capture call and cleared again when
    # the re-check shows nothing was captured, so a set one means an earlier
    # /execute sent a capture whose result we still do not know.
    known = db.get(PaymentOrder, payment_id)
    capture_tried_before = known is not None and known.payer_id is not None
    payment = _find_payment(payment_id, capture_tried_before=capture_tried_before)
    order = _order_from_payment(payment, user_id, db)
    if order.status == 'credited':
        return {'success': True, 'tokens_credited': order.tokens, 'amount': order.amount}
    order.payer_id = payer_id
    db.commit()
    if payment.state != 'approved':
        outcome_unknown = False
        try:
            executed = payment.execute({'payer_id': payer_id})
        except Exception as exc:
            # Either way the re-check below decides: a timeout can occur after
            # a successful remote capture, and a 422 PAYMENT_ALREADY_DONE on a
            # browser retry means an earlier capture did go through.
            executed, outcome_unknown = False, _capture_outcome_unknown(exc)
            logging.getLogger(__name__).warning(
                "PayPal capture for %s raised %s (outcome %s)", payment_id, type(exc).__name__,
                "unknown" if outcome_unknown else "refused")
        payment = _find_payment(payment_id, after_capture=True, executed=bool(executed),
                                capture_tried_before=capture_tried_before)
        if not executed and payment.state != 'approved':
            # The re-check got through and shows nothing captured, so no
            # capture is in doubt any more. Leaving payer_id set made a retry
            # whose first lookup timed out answer "pending"; the page then
            # stopped retrying and a buyer who was never charged waited while
            # the order expired (T-516).
            order.payer_id = None
            db.commit()
            if outcome_unknown:
                # PayPal never applied the capture (e.g. a refused connection
                # it never saw), so the buyer is not charged. reconcile never
                # executes a sale, so only a retried /execute can finish it;
                # answering "pending" here left the order unpaid forever.
                raise PaymentNotCapturedError("Payment capture did not reach PayPal; retry /execute")
            raise RuntimeError("Payment is not captured; retry payment confirmation")
    return _credit_captured_payment(payment, order, db)


def reconcile_payments():
    """Recover pending credits. Never initiate an unapproved remote sale."""
    if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
        return
    from database import SessionLocal
    with SessionLocal() as db:
        ids = [row[0] for row in db.query(PaymentOrder.payment_id)
               .filter(PaymentOrder.status.in_(['created', 'captured']))
               .order_by(PaymentOrder.updated_at).limit(100).all()]
    for payment_id in ids:
        with SessionLocal() as db:
            order = None
            try:
                order = db.get(PaymentOrder, payment_id)
                if order is None or order.status == 'credited':
                    continue
                payment = paypalrestsdk.Payment.find(payment_id)
                if payment.state == 'approved':
                    order = _order_from_payment(payment, order.user_id, db)
                    _credit_captured_payment(payment, order, db)
                elif order.status == 'created' and order.created_at < datetime.utcnow() - timedelta(days=30):
                    order.status = 'expired'
            except Exception as exc:
                db.rollback()
                order = db.get(PaymentOrder, payment_id)
                if order is not None:
                    order.error_message = str(exc)[:1000]
                logging.getLogger(__name__).exception("Payment reconciliation pending for %s", payment_id)
            finally:
                if order is not None:
                    order.updated_at = datetime.utcnow()
                    db.commit()


def get_packages():
    """Get available token packages."""
    return {
        "packages": [
            {
                "id": "starter",
                "name": "Starter Pack",
                "tokens": 500,
                "price": 5.00,
                "currency": "USD",
            },
            {
                "id": "popular",
                "name": "Popular Pack",
                "tokens": 1000,
                "price": 9.00,
                "currency": "USD",
                "badge": "Most Popular",
            },
            {
                "id": "best_value",
                "name": "Best Value Pack",
                "tokens": 2500,
                "price": 20.00,
                "currency": "USD",
                "badge": "Best Value",
            },
        ]
    }
