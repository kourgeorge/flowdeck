"""PayPal reconciliation and the execute-timeout recovery path, with a fake PayPal and temporary SQLite.

reconcile_payments() is the only way a paid order whose local credit failed (or
whose browser closed before /execute) ever gets its tokens, so it must credit
exactly once, expire stale orders and survive PayPal errors without losing state.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from paypalrestsdk import exceptions as paypalrestsdk_exceptions
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from models.db_models import PaymentOrder, Usage, User
from services import paypal_service as service
from services import token_service


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    # reconcile_payments imports SessionLocal from database at call time.
    monkeypatch.setattr(database, 'SessionLocal', sessions)
    # reconcile_payments returns early unless credentials are set.
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_ID', 'test-client')
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_SECRET', 'test-secret')
    with sessions() as db:
        # Default User keeps its 1000 sign-up tokens, so a 500 purchase ends
        # at 1500 in the ledger, not 500.
        db.add(User(id=1, email='buyer@example.invalid'))
        db.commit()
        subject = db.get(User, 1).auth_subject
    yield SimpleNamespace(engine=engine, sessions=sessions, subject=subject)
    engine.dispose()


def _fake_payment(subject, payment_id='PAY-test', state='approved', sale_state='completed'):
    amount = SimpleNamespace(total='5.00', currency='USD')
    resources = []
    if sale_state is not None:
        resources = [SimpleNamespace(sale=SimpleNamespace(id='SALE-test', state=sale_state, amount=amount))]
    return SimpleNamespace(id=payment_id, state=state, transactions=[SimpleNamespace(
        custom=f'{subject}:starter:500', amount=amount, related_resources=resources)])


def _add_order(runtime, payment_id='PAY-test', status='created', created_at=None):
    with runtime.sessions() as db:
        order = PaymentOrder(payment_id=payment_id, user_id=1, package_id='starter',
                             tokens=500, amount='5.00', status=status)
        if created_at is not None:
            order.created_at = created_at
            order.updated_at = created_at
        db.add(order)
        db.commit()


def _purchase_count(runtime):
    with runtime.sessions() as db:
        return db.query(Usage).filter_by(transaction_type='purchase').count()


def _order(runtime, payment_id='PAY-test'):
    with runtime.sessions() as db:
        order = db.get(PaymentOrder, payment_id)
        db.expunge(order)
        return order


def test_reconcile_credits_captured_order_once(runtime, monkeypatch):
    _add_order(runtime, status='captured')
    payment = _fake_payment(runtime.subject)
    payment.execute = Mock(side_effect=AssertionError('reconcile must never execute a sale'))
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)

    service.reconcile_payments()
    assert _order(runtime).status == 'credited'
    assert _purchase_count(runtime) == 1
    with runtime.sessions() as db:
        assert token_service.get_balance_from_ledger(1, db) == 1500

    service.reconcile_payments()
    assert _purchase_count(runtime) == 1
    with runtime.sessions() as db:
        assert token_service.get_balance_from_ledger(1, db) == 1500


def test_reconcile_expires_unapproved_order_older_than_30_days(runtime, monkeypatch):
    _add_order(runtime, created_at=datetime.utcnow() - timedelta(days=31))
    payment = _fake_payment(runtime.subject, state='created', sale_state=None)
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)

    service.reconcile_payments()

    assert _order(runtime).status == 'expired'
    assert _purchase_count(runtime) == 0


def test_reconcile_keeps_recent_unapproved_order_created(runtime, monkeypatch):
    _add_order(runtime, created_at=datetime.utcnow() - timedelta(days=29))
    payment = _fake_payment(runtime.subject, state='created', sale_state=None)
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)

    service.reconcile_payments()

    assert _order(runtime).status == 'created'
    assert _purchase_count(runtime) == 0


def test_reconcile_records_error_when_paypal_lookup_fails(runtime, monkeypatch):
    _add_order(runtime)

    def find(_id):
        raise ConnectionError('PayPal unreachable')
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', find)

    service.reconcile_payments()

    order = _order(runtime)
    assert order.status == 'created'
    assert 'PayPal unreachable' in order.error_message
    assert _purchase_count(runtime) == 0


def test_reconcile_does_nothing_without_paypal_credentials(runtime, monkeypatch):
    _add_order(runtime, status='captured')
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_ID', None)
    find = Mock()
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', find)

    service.reconcile_payments()

    assert find.call_count == 0
    assert _order(runtime).status == 'captured'


def test_execute_timeout_after_remote_capture_credits_once(runtime, monkeypatch):
    _add_order(runtime)
    before = _fake_payment(runtime.subject, state='created', sale_state=None)
    before.execute = Mock(side_effect=TimeoutError('read timed out'))
    after = _fake_payment(runtime.subject)
    after.execute = Mock(side_effect=AssertionError('must not recapture'))
    lookups = iter([before, after, after])
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: next(lookups))

    with runtime.sessions() as db:
        result = service.execute_payment('PAY-test', 'payer', db, user_id=1)
        assert result['tokens_credited'] == 500
        # A browser retry after the timeout must not credit again.
        assert service.execute_payment('PAY-test', 'payer', db, user_id=1)['success']

    assert before.execute.call_count == 1
    assert _order(runtime).status == 'credited'
    assert _purchase_count(runtime) == 1


def _not_captured_payment(runtime, monkeypatch):
    _add_order(runtime)
    payment = _fake_payment(runtime.subject, state='created', sale_state=None)
    payment.execute = Mock(return_value=False)
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)
    return payment


def test_execute_not_captured_raises_and_credits_nothing(runtime, monkeypatch):
    _not_captured_payment(runtime, monkeypatch)

    with runtime.sessions() as db:
        with pytest.raises(RuntimeError):
            service.execute_payment('PAY-test', 'payer', db, user_id=1)

    assert _order(runtime).status == 'created'
    assert _purchase_count(runtime) == 0


def test_execute_endpoint_returns_500_when_not_captured(runtime, monkeypatch):
    from auth import get_current_user
    from routers import payments
    _not_captured_payment(runtime, monkeypatch)
    app = FastAPI()
    app.include_router(payments.router)

    def get_db():
        with runtime.sessions() as db:
            yield db
    app.dependency_overrides[database.get_db] = get_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)

    response = TestClient(app).post('/api/payments/execute', params={'payment_id': 'PAY-test', 'PayerID': 'payer'})

    assert response.status_code == 500
    assert _purchase_count(runtime) == 0


# Tamper checks: _order_from_payment must reject a payment that does not belong
# to the caller or does not match a real package, before anything is credited.

def _add_other_user(runtime):
    with runtime.sessions() as db:
        db.add(User(id=2, email='other@example.invalid'))
        db.commit()


def _tampered(runtime, monkeypatch, custom=None, total='5.00'):
    payment = _fake_payment(runtime.subject)
    transaction = payment.transactions[0]
    if custom is not None:
        transaction.custom = custom
    transaction.amount = SimpleNamespace(total=total, currency='USD')
    payment.execute = Mock(side_effect=AssertionError('tampered payment must not be executed'))
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)
    return payment


def _assert_not_credited(runtime, order_expected):
    assert _purchase_count(runtime) == 0
    with runtime.sessions() as db:
        order = db.get(PaymentOrder, 'PAY-test')
        if order_expected:
            assert order.status == 'created'
        else:
            assert order is None


def test_execute_rejects_other_users_payment(runtime, monkeypatch):
    _add_other_user(runtime)
    _add_order(runtime)
    _tampered(runtime, monkeypatch)

    with runtime.sessions() as db:
        with pytest.raises(ValueError):
            service.execute_payment('PAY-test', 'payer', db, user_id=2)

    _assert_not_credited(runtime, order_expected=True)
    with runtime.sessions() as db:
        assert db.query(Usage).filter_by(user_id=2, transaction_type='purchase').count() == 0


def test_execute_rejects_custom_field_with_inflated_tokens(runtime, monkeypatch):
    _add_order(runtime)
    _tampered(runtime, monkeypatch, custom=f'{runtime.subject}:starter:2500')

    with runtime.sessions() as db:
        with pytest.raises(ValueError):
            service.execute_payment('PAY-test', 'payer', db, user_id=1)

    _assert_not_credited(runtime, order_expected=True)


def test_execute_rejects_best_value_paid_at_starter_price(runtime, monkeypatch):
    _tampered(runtime, monkeypatch, custom=f'{runtime.subject}:best_value:2500', total='5.00')

    with runtime.sessions() as db:
        with pytest.raises(ValueError):
            service.execute_payment('PAY-test', 'payer', db, user_id=1)

    _assert_not_credited(runtime, order_expected=False)


def test_execute_rejects_garbage_custom_field(runtime, monkeypatch):
    _add_order(runtime)
    _tampered(runtime, monkeypatch, custom='garbage')

    with runtime.sessions() as db:
        with pytest.raises(ValueError):
            service.execute_payment('PAY-test', 'payer', db, user_id=1)

    _assert_not_credited(runtime, order_expected=True)


@pytest.mark.parametrize('user_id, custom, total, order_expected', [
    (2, None, '5.00', True),
    (1, 'SUBJECT:starter:2500', '5.00', True),
    (1, 'SUBJECT:best_value:2500', '5.00', False),
    (1, 'garbage', '5.00', True),
], ids=['other_user', 'inflated_tokens', 'best_value_underpaid', 'garbage_custom'])
def test_execute_endpoint_returns_400_for_tampered_payment(runtime, monkeypatch, user_id, custom, total, order_expected):
    from auth import get_current_user
    from routers import payments
    _add_other_user(runtime)
    if order_expected:
        _add_order(runtime)
    if custom is not None:
        custom = custom.replace('SUBJECT', runtime.subject)
    _tampered(runtime, monkeypatch, custom=custom, total=total)
    app = FastAPI()
    app.include_router(payments.router)

    def get_db():
        with runtime.sessions() as db:
            yield db
    app.dependency_overrides[database.get_db] = get_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=user_id)

    response = TestClient(app).post('/api/payments/execute', params={'payment_id': 'PAY-test', 'PayerID': 'payer'})

    assert response.status_code == 400, response.text
    _assert_not_credited(runtime, order_expected)


# A sale held by PayPal (fraud review, eCheck) is paid, not failed: the buyer
# gets 202 pending and reconcile_payments is the only path that credits it.

def _client(runtime, user_id=1):
    from auth import get_current_user
    from routers import payments
    app = FastAPI()
    app.include_router(payments.router)

    def get_db():
        with runtime.sessions() as db:
            yield db
    app.dependency_overrides[database.get_db] = get_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


def _execute(client):
    return client.post('/api/payments/execute', params={'payment_id': 'PAY-test', 'PayerID': 'payer'})


def test_execute_pending_sale_returns_pending(runtime, monkeypatch):
    payment = _fake_payment(runtime.subject, sale_state='pending')
    payment.execute = Mock(side_effect=AssertionError('approved sale must not be executed again'))
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)

    response = _execute(_client(runtime))

    assert response.status_code == 202, response.text
    assert response.json() == {'status': 'pending',
                               'detail': 'Payment received; your tokens will be added within a few minutes.'}
    assert _order(runtime).status == 'created'
    assert _purchase_count(runtime) == 0

    # Still pending at the next reconcile: nothing credited yet.
    service.reconcile_payments()
    assert _purchase_count(runtime) == 0

    payment.transactions[0].related_resources[0].sale.state = 'completed'
    service.reconcile_payments()
    service.reconcile_payments()
    assert _order(runtime).status == 'credited'
    assert _purchase_count(runtime) == 1
    with runtime.sessions() as db:
        assert token_service.get_balance_from_ledger(1, db) == 1500


NOT_CAPTURED_DETAIL = ("We couldn't confirm your payment with PayPal yet. Please wait a moment while we "
                       "retry; you have not been charged until this succeeds.")


def test_execute_capture_error_not_yet_approved_returns_retryable_503(runtime, monkeypatch):
    # A refused connection PayPal never saw: the payment stays 'created', and
    # reconcile never captures, so the buyer must not be told "received".
    _add_order(runtime)
    payment = _fake_payment(runtime.subject, state='created', sale_state=None)
    payment.execute = Mock(side_effect=ConnectionError('connection refused'))
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)

    response = _execute(_client(runtime))

    assert response.status_code == 503, response.text
    assert response.headers['Retry-After'] == '5'
    assert response.json() == {'status': 'retry', 'detail': NOT_CAPTURED_DETAIL}
    assert 'received' not in response.text.lower()
    assert _order(runtime).status == 'created'
    assert _purchase_count(runtime) == 0


def test_execute_retry_after_capture_error_credits_once(runtime, monkeypatch):
    _add_order(runtime)
    payment = _fake_payment(runtime.subject, state='created', sale_state=None)
    payment.execute = Mock(side_effect=ConnectionError('connection refused'))
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)
    client = _client(runtime)

    assert _execute(client).status_code == 503

    # The browser retries and this time PayPal applies the capture.
    captured = _fake_payment(runtime.subject)

    def execute(_body):
        monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: captured)
        return True
    payment.execute = Mock(side_effect=execute)

    response = _execute(client)
    assert response.status_code == 200, response.text
    assert response.json()['tokens_credited'] == 500
    # A further retry (e.g. a double-fired timer) must not credit again.
    assert _execute(client).status_code == 200
    service.reconcile_payments()

    assert payment.execute.call_count == 1
    assert _order(runtime).status == 'credited'
    assert _purchase_count(runtime) == 1
    with runtime.sessions() as db:
        assert token_service.get_balance_from_ledger(1, db) == 1500


def test_execute_capture_error_but_approved_with_pending_sale_returns_202(runtime, monkeypatch):
    _add_order(runtime)
    before = _fake_payment(runtime.subject, state='created', sale_state=None)
    before.execute = Mock(side_effect=TimeoutError('read timed out'))
    after = _fake_payment(runtime.subject, sale_state='pending')
    lookups = iter([before, after])
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: next(lookups))

    response = _execute(_client(runtime))

    assert response.status_code == 202, response.text
    assert response.json()['status'] == 'pending'
    assert _order(runtime).status == 'created'
    assert _purchase_count(runtime) == 0


@pytest.mark.parametrize('error', [
    paypalrestsdk_exceptions.ResourceInvalid(SimpleNamespace(status_code=422, reason='Unprocessable Entity')),
    paypalrestsdk_exceptions.UnauthorizedAccess(SimpleNamespace(status_code=401, reason='Unauthorized')),
], ids=['422', '401'])
def test_execute_capture_refused_returns_500_not_pending(runtime, monkeypatch, error):
    # paypalrestsdk raises for every HTTP error except 400; a clear refusal is
    # a failure, not "received" and not a reason to retry.
    _add_order(runtime)
    payment = _fake_payment(runtime.subject, state='created', sale_state=None)
    payment.execute = Mock(side_effect=error)
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)

    response = _execute(_client(runtime))

    assert response.status_code == 500, response.text
    assert response.json()['detail'] == 'Failed to execute payment. Please contact support.'
    assert 'received' not in response.text.lower()
    assert 'Retry-After' not in response.headers
    assert _order(runtime).status == 'created'
    assert _purchase_count(runtime) == 0


def test_execute_paypal_server_error_returns_retryable_503(runtime, monkeypatch):
    _add_order(runtime)
    payment = _fake_payment(runtime.subject, state='created', sale_state=None)
    payment.execute = Mock(side_effect=paypalrestsdk_exceptions.ServerError(SimpleNamespace(status_code=503)))
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)

    response = _execute(_client(runtime))

    assert response.status_code == 503, response.text
    assert _purchase_count(runtime) == 0


def test_execute_amount_mismatch_returns_400(runtime, monkeypatch):
    _add_order(runtime)
    payment = _fake_payment(runtime.subject)
    payment.transactions[0].related_resources[0].sale.amount = SimpleNamespace(total='1.00', currency='USD')
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)

    response = _execute(_client(runtime))

    assert response.status_code == 400, response.text
    assert _purchase_count(runtime) == 0


def test_execute_unexpected_error_hides_raw_text(runtime, monkeypatch):
    _not_captured_payment(runtime, monkeypatch)

    response = _execute(_client(runtime))

    assert response.status_code == 500
    assert 'retry payment confirmation' not in response.text
