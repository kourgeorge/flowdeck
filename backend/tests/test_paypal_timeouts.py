"""Every PayPal HTTP call carries a timeout, with requests.request faked.

paypalrestsdk 1.13.1 sends no timeout, so a PayPal that never answers would
hang checkout and, because reconcile_payments runs with max_instances=1, stop
every later reconcile run. These tests drive the real SDK classes down to
requests.request so the token fetch is covered too, not just Payment calls.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import paypalrestsdk
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from models.db_models import PaymentOrder, Usage, User
from services import paypal_service as service

TOKEN = {'access_token': 'tok', 'token_type': 'Bearer', 'expires_in': 3600}


def _response(body, status=200):
    return SimpleNamespace(status_code=status, reason='OK', headers={},
                           content=json.dumps(body).encode('utf-8'))


def _payment_json(subject, payment_id, state='approved', sale_state='completed'):
    amount = {'total': '5.00', 'currency': 'USD'}
    resources = [{'sale': {'id': f'SALE-{payment_id}', 'state': sale_state, 'amount': amount}}] if sale_state else []
    return {'id': payment_id, 'state': state, 'transactions': [
        {'custom': f'{subject}:starter:500', 'amount': amount, 'related_resources': resources}]}


@pytest.fixture
def fake_http(monkeypatch):
    """Fresh default Api (no cached token) and a recorder for requests.request."""
    monkeypatch.setattr(paypalrestsdk.api, '__api__', service._TimeoutApi(
        {'mode': 'sandbox', 'client_id': 'test-client', 'client_secret': 'test-secret'}))
    calls = []
    routes = {}  # (method, url suffix) -> body dict or exception

    def fake_request(method, url, **kwargs):
        calls.append(SimpleNamespace(method=method, url=url, kwargs=kwargs))
        if url.endswith('/v1/oauth2/token'):
            return _response(TOKEN)
        for (m, suffix), result in routes.items():
            if m == method and url.endswith(suffix):
                if isinstance(result, Exception):
                    raise result
                return _response(result)
        raise AssertionError(f'unexpected PayPal call {method} {url}')

    monkeypatch.setattr(paypalrestsdk.api.requests, 'request', fake_request)
    return SimpleNamespace(calls=calls, routes=routes)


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
        subject = db.get(User, 1).auth_subject
    yield SimpleNamespace(sessions=sessions, subject=subject)
    engine.dispose()


def _add_order(runtime, payment_id, updated_at):
    with runtime.sessions() as db:
        db.add(PaymentOrder(payment_id=payment_id, user_id=1, package_id='starter', tokens=500,
                            amount='5.00', status='created', created_at=updated_at, updated_at=updated_at))
        db.commit()


def test_service_installs_timeout_api_as_sdk_default():
    # Set at import by paypal_service; no fixture replaces it here.
    assert isinstance(paypalrestsdk.api.default(), service._TimeoutApi)
    connect, read = service.PAYPAL_TIMEOUT
    assert connect > 0 and read > 0


def test_token_find_create_execute_all_pass_a_timeout(fake_http):
    fake_http.routes[('GET', '/v1/payments/payment/PAY-1')] = {'id': 'PAY-1', 'state': 'created'}
    fake_http.routes[('POST', '/v1/payments/payment')] = {'id': 'PAY-1', 'state': 'created', 'links': []}
    fake_http.routes[('POST', '/v1/payments/payment/PAY-1/execute')] = {'id': 'PAY-1', 'state': 'approved'}

    assert paypalrestsdk.Payment({'intent': 'sale'}).create()
    payment = paypalrestsdk.Payment.find('PAY-1')
    assert payment.execute({'payer_id': 'payer'})

    urls = [c.url for c in fake_http.calls]
    assert any(u.endswith('/v1/oauth2/token') for u in urls)
    assert any(u.endswith('/PAY-1/execute') for u in urls)
    assert len(fake_http.calls) == 4  # token once (cached), create, find, execute
    for call in fake_http.calls:
        assert call.kwargs.get('timeout') == service.PAYPAL_TIMEOUT, call.url


def test_execute_timeout_returns_retryable_503(runtime, fake_http):
    from auth import get_current_user
    from routers import payments
    _add_order(runtime, 'PAY-test', datetime.utcnow())
    fake_http.routes[('POST', '/PAY-test/execute')] = requests.exceptions.ReadTimeout('read timed out')
    fake_http.routes[('GET', '/v1/payments/payment/PAY-test')] = _payment_json(
        runtime.subject, 'PAY-test', state='created', sale_state=None)
    app = FastAPI()
    app.include_router(payments.router)

    def get_db():
        with runtime.sessions() as db:
            yield db
    app.dependency_overrides[database.get_db] = get_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)

    response = TestClient(app).post('/api/payments/execute', params={'payment_id': 'PAY-test', 'PayerID': 'payer'})

    assert response.status_code == 503, response.text
    assert response.json()['status'] == 'retry'
    with runtime.sessions() as db:
        assert db.get(PaymentOrder, 'PAY-test').status == 'created'
        assert db.query(Usage).filter_by(transaction_type='purchase').count() == 0


def test_reconcile_timeout_on_one_order_does_not_stop_the_next(runtime, fake_http):
    now = datetime.utcnow()
    _add_order(runtime, 'PAY-slow', now - timedelta(minutes=10))  # processed first
    _add_order(runtime, 'PAY-ok', now - timedelta(minutes=5))
    fake_http.routes[('GET', '/v1/payments/payment/PAY-slow')] = requests.exceptions.ReadTimeout('read timed out')
    fake_http.routes[('GET', '/v1/payments/payment/PAY-ok')] = _payment_json(runtime.subject, 'PAY-ok')

    service.reconcile_payments()

    with runtime.sessions() as db:
        slow = db.get(PaymentOrder, 'PAY-slow')
        assert slow.status == 'created'
        assert 'timed out' in slow.error_message
        assert db.get(PaymentOrder, 'PAY-ok').status == 'credited'
    assert all(c.kwargs.get('timeout') == service.PAYPAL_TIMEOUT for c in fake_http.calls)
