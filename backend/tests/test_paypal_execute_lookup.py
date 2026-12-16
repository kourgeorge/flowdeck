"""Payment.find failures inside /execute, with a fake PayPal and temporary SQLite.

T-328 sorted capture errors into "outcome unknown" (retry) and "refused", but
the two lookups around the capture had no handling: a timeout reached the
router catch-all as 500 "contact support", which the success page never
retries. A buyer whose capture went through was told it failed and might pay
twice; one whose first lookup timed out could not finish at all.
"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from paypalrestsdk import exceptions as paypal_exceptions
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from models.db_models import PaymentOrder, Usage, User
from services import paypal_service as service


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, 'SessionLocal', sessions)
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_ID', 'test-client')
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_SECRET', 'test-secret')
    with sessions() as db:
        db.add(User(id=1, email='buyer@example.invalid'))
        db.commit()
        db.add(PaymentOrder(payment_id='PAY-test', user_id=1, package_id='starter',
                            tokens=500, amount='5.00', status='created'))
        db.commit()
        subject = db.get(User, 1).auth_subject
    yield SimpleNamespace(sessions=sessions, subject=subject)
    engine.dispose()


def _payment(subject, state='approved', sale_state='completed'):
    amount = SimpleNamespace(total='5.00', currency='USD')
    resources = [SimpleNamespace(sale=SimpleNamespace(id='SALE-test', state=sale_state, amount=amount))] \
        if sale_state else []
    return SimpleNamespace(id='PAY-test', state=state, transactions=[SimpleNamespace(
        custom=f'{subject}:starter:500', amount=amount, related_resources=resources)])


def _lookups(monkeypatch, *results):
    """Payment.find returns (or raises) each result in turn."""
    queue = list(results)

    def find(_id):
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', find)
    return queue


def _post_execute(runtime):
    from auth import get_current_user
    from routers import payments
    app = FastAPI()
    app.include_router(payments.router)

    def get_db():
        with runtime.sessions() as db:
            yield db
    app.dependency_overrides[database.get_db] = get_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    return TestClient(app).post('/api/payments/execute', params={'payment_id': 'PAY-test', 'PayerID': 'payer'})


def _state(runtime):
    with runtime.sessions() as db:
        return (db.get(PaymentOrder, 'PAY-test').status,
                db.query(Usage).filter_by(transaction_type='purchase').count())


def test_first_lookup_timeout_is_retryable_503_and_credits_nothing(runtime, monkeypatch):
    _lookups(monkeypatch, requests.exceptions.ReadTimeout('read timed out'))

    response = _post_execute(runtime)

    from routers import payments
    assert response.status_code == 503, response.text
    # "retry" is the not-charged 503; the may-be-charged one says "confirming".
    assert response.json() == {'status': 'retry', 'detail': payments.NOT_CAPTURED_DETAIL}
    assert response.json()['status'] != 'confirming'
    assert response.headers['Retry-After']
    assert _state(runtime) == ('created', 0)


def test_first_lookup_paypal_5xx_is_retryable_503(runtime, monkeypatch):
    _lookups(monkeypatch, paypal_exceptions.ServerError(SimpleNamespace(status_code=503, reason='Unavailable')))

    response = _post_execute(runtime)

    assert response.status_code == 503, response.text
    assert _state(runtime) == ('created', 0)


def test_recheck_timeout_after_successful_capture_is_pending_and_reconcile_credits_once(runtime, monkeypatch):
    before = _payment(runtime.subject, state='created', sale_state=None)
    before.execute = Mock(return_value=True)
    after = _payment(runtime.subject)
    after.execute = Mock(side_effect=AssertionError('must not recapture'))
    _lookups(monkeypatch, before, requests.exceptions.ReadTimeout('read timed out'), after, after)

    response = _post_execute(runtime)

    # Charged, so never "failed" or "not charged": the existing pending answer.
    assert response.status_code == 202, response.text
    assert response.json()['status'] == 'pending'
    assert _state(runtime) == ('created', 0)

    service.reconcile_payments()
    assert _state(runtime) == ('credited', 1)
    # A later browser retry sees the credited order and does not credit again.
    assert _post_execute(runtime).status_code == 200
    assert _state(runtime) == ('credited', 1)
    assert before.execute.call_count == 1


def test_recheck_timeout_after_failed_capture_is_503_without_not_charged_claim(runtime, monkeypatch):
    from routers import payments
    before = _payment(runtime.subject, state='created', sale_state=None)
    before.execute = Mock(side_effect=requests.exceptions.ReadTimeout('read timed out'))
    _lookups(monkeypatch, before, requests.exceptions.ReadTimeout('read timed out'))

    response = _post_execute(runtime)

    assert response.status_code == 503, response.text
    assert response.json() == {'status': 'confirming', 'detail': payments.CONFIRMING_DETAIL}
    assert response.headers['Retry-After'] == str(payments.NOT_CAPTURED_RETRY_AFTER_SECONDS)
    assert 'not been charged' not in response.json()['detail']
    assert _state(runtime) == ('created', 0)


def test_retry_after_unknown_capture_never_claims_not_charged(runtime, monkeypatch):
    # Capture times out (PayPal may have taken the money), then every lookup
    # times out. The success page turns a final 503 into "you have not been
    # charged, try again", so retries must answer "pending", not 503.
    from routers import payments
    before = _payment(runtime.subject, state='created', sale_state=None)
    before.execute = Mock(side_effect=requests.exceptions.ReadTimeout('read timed out'))
    timeout = requests.exceptions.ReadTimeout('read timed out')
    _lookups(monkeypatch, before, timeout, timeout, timeout, timeout)

    first = _post_execute(runtime)
    assert first.status_code == 503
    assert first.json() == {'status': 'confirming', 'detail': payments.CONFIRMING_DETAIL}

    for _ in range(3):
        retry = _post_execute(runtime)
        assert retry.status_code == 202, retry.text
        assert retry.json() == {'status': 'pending', 'detail': payments.OUTCOME_PENDING_DETAIL}
        assert 'not been charged' not in retry.text
    assert _state(runtime) == ('created', 0)
    assert before.execute.call_count == 1


def test_retry_after_confirmed_not_captured_stays_retryable(runtime, monkeypatch):
    # The capture fails to connect but the re-check gets through and shows the
    # payment still 'created': the buyer was told "not charged". If the retry's
    # first lookup then times out it must stay a 503 retry, not 202 pending,
    # or the page stops retrying and the unpaid order just expires.
    before = _payment(runtime.subject, state='created', sale_state=None)
    before.execute = Mock(side_effect=requests.exceptions.ConnectionError('connection refused'))
    rechecked = _payment(runtime.subject, state='created', sale_state=None)
    _lookups(monkeypatch, before, rechecked, requests.exceptions.ReadTimeout('read timed out'))

    first = _post_execute(runtime)
    assert first.status_code == 503, first.text
    assert first.json()['status'] == 'retry'

    retry = _post_execute(runtime)
    assert retry.status_code == 503, retry.text
    assert retry.json()['status'] == 'retry'
    assert _state(runtime) == ('created', 0)
    assert before.execute.call_count == 1


def test_payment_not_found_is_404_not_retryable(runtime, monkeypatch):
    _lookups(monkeypatch, paypal_exceptions.ResourceNotFound(SimpleNamespace(status_code=404, reason='Not Found')))

    response = _post_execute(runtime)

    from routers import payments
    assert response.status_code == 404, response.text
    assert response.json() == {'detail': payments.NOT_FOUND_DETAIL}
    assert 'Retry-After' not in response.headers
    assert _state(runtime) == ('created', 0)


def test_other_paypal_4xx_on_lookup_is_400(runtime, monkeypatch):
    _lookups(monkeypatch, paypal_exceptions.BadRequest(SimpleNamespace(status_code=400, reason='Bad Request'),
                                                       content='{"secret": "raw body"}'))

    response = _post_execute(runtime)

    assert response.status_code == 400, response.text
    assert 'raw body' not in response.text
