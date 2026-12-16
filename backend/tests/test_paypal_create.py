"""POST /api/payments/create and paypal_service.create_payment, with a fake PayPal and temporary SQLite.

create_payment writes the PaymentOrder row that execute_payment and
reconcile_payments later trust for the token count and price, so a bad request
must leave no row behind and a good one must store exactly what PayPal is told.
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from models.db_models import PaymentOrder, Usage, User
from services import paypal_service as service
from services import token_service


def _ns(value):
    """Turn the request dict into attribute access, like paypalrestsdk resources."""
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _ns(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_ns(v) for v in value]
    return value


class FakePayment:
    """Stands in for paypalrestsdk.Payment; tests set the class attributes."""
    create_result = True
    links = [SimpleNamespace(rel='approval_url', href='https://paypal.example/approve?token=EC-1')]
    error = None
    created = []

    def __init__(self, data):
        self.data = data
        self.id = 'PAY-create-test'
        self.state = 'created'
        self.transactions = _ns(data['transactions'])
        type(self).created.append(self)

    def create(self):
        return self.create_result

    @classmethod
    def find(cls, _id):
        raise AssertionError('find is replaced per test')


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_ID', 'test-client')
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_SECRET', 'test-secret')
    fake = type('FakePaymentForTest', (FakePayment,), {'created': []})
    monkeypatch.setattr(service.paypalrestsdk, 'Payment', fake)
    with sessions() as db:
        db.add(User(id=1, email='buyer@example.invalid'))
        db.commit()
        subject = db.get(User, 1).auth_subject

    from auth import get_current_user
    from routers import payments
    app = FastAPI()
    app.include_router(payments.router)

    def get_db():
        with sessions() as db:
            yield db
    app.dependency_overrides[database.get_db] = get_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)

    yield SimpleNamespace(sessions=sessions, subject=subject, fake=fake, client=TestClient(app))
    engine.dispose()


def _create(runtime, package_id='starter'):
    return runtime.client.post('/api/payments/create', json={'package_id': package_id})


def _orders(runtime):
    with runtime.sessions() as db:
        orders = db.query(PaymentOrder).all()
        for order in orders:
            db.expunge(order)
        return orders


def test_create_unknown_package_returns_400_and_saves_no_order(runtime):
    response = _create(runtime, 'gold')

    assert response.status_code == 400, response.text
    assert 'gold' in response.json()['detail']
    assert runtime.fake.created == []
    assert _orders(runtime) == []


def test_create_without_paypal_credentials_returns_400(runtime, monkeypatch):
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_SECRET', None)

    response = _create(runtime)

    assert response.status_code == 400, response.text
    assert 'not configured' in response.json()['detail']
    assert runtime.fake.created == []
    assert _orders(runtime) == []


CREATE_FAILED = {'detail': 'Failed to create payment. Please try again.'}


def test_create_paypal_failure_returns_500_fixed_message_and_saves_no_order(runtime):
    # PayPal's error dict carries its debug_id and request details; they belong
    # in our log, not in the answer to the caller.
    runtime.fake.create_result = False
    runtime.fake.error = {'name': 'INTERNAL_SERVICE_ERROR', 'debug_id': 'dbg-SECRET-7f3a'}

    response = _create(runtime)

    assert response.status_code == 500, response.text
    assert response.json() == CREATE_FAILED
    assert 'debug_id' not in response.text and 'dbg-SECRET-7f3a' not in response.text
    assert _orders(runtime) == []


def test_create_paypal_raising_returns_500_fixed_message(runtime, monkeypatch):
    def boom(self):
        raise ConnectionError("HTTPSConnectionPool(host='api.sandbox.paypal.com') debug_id=dbg-9")
    monkeypatch.setattr(runtime.fake, 'create', boom)

    response = _create(runtime)

    assert response.status_code == 500, response.text
    assert response.json() == CREATE_FAILED
    assert 'paypal.com' not in response.text and 'debug_id' not in response.text
    assert _orders(runtime) == []


def test_create_db_commit_failure_returns_500_without_sql(runtime, monkeypatch):
    # A DB error's text is the full INSERT with the buyer's id, package and price.
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    def failing_commit(self):
        raise OperationalError(
            "INSERT INTO payment_orders (payment_id, user_id, package_id, tokens, amount) "
            "VALUES (?, ?, ?, ?, ?)", ('PAY-create-test', 1, 'starter', 500, '5.00'),
            Exception('database is locked'))
    # Patched only around the request, so _orders below can still read.
    with monkeypatch.context() as m:
        m.setattr(Session, 'commit', failing_commit)
        response = _create(runtime)

    assert response.status_code == 500, response.text
    assert response.json() == CREATE_FAILED
    assert 'INSERT INTO payment_orders' not in response.text
    assert 'database is locked' not in response.text
    assert _orders(runtime) == []


def test_create_without_approval_link_returns_500_and_saves_no_order(runtime):
    # The order is only saved after the approval_url is found, so no dead
    # 'created' row is left behind.
    runtime.fake.links = [SimpleNamespace(rel='self', href='https://paypal.example/self')]

    response = _create(runtime)

    assert response.status_code == 500, response.text
    assert response.json() == CREATE_FAILED
    assert _orders(runtime) == []


def test_create_success_returns_approval_url_and_saves_starter_order(runtime):
    response = _create(runtime)

    assert response.status_code == 200, response.text
    assert response.json() == {'payment_id': 'PAY-create-test',
                               'approval_url': 'https://paypal.example/approve?token=EC-1'}
    [order] = _orders(runtime)
    assert (order.user_id, order.package_id, order.tokens, order.amount, order.status) == \
        (1, 'starter', 500, '5.00', 'created')
    [payment] = runtime.fake.created
    assert payment.data['transactions'][0]['custom'] == f'{runtime.subject}:starter:500'
    assert payment.data['transactions'][0]['amount'] == {'total': '5.00', 'currency': 'USD'}


def test_created_payment_is_accepted_by_execute_payment_and_credits_500(runtime, monkeypatch):
    # The buyer is a default User (1000 sign-up tokens, no ledger rows), so
    # the 500 bought land on top of those 1000.
    assert _create(runtime).status_code == 200
    [payment] = runtime.fake.created
    # Mark the very payment create_payment built as approved with a settled
    # sale, so execute_payment checks the custom field create_payment wrote.
    payment.state = 'approved'
    payment.transactions[0].related_resources = [SimpleNamespace(sale=SimpleNamespace(
        id='SALE-1', state='completed', amount=SimpleNamespace(total='5.00', currency='USD')))]
    monkeypatch.setattr(runtime.fake, 'find', classmethod(lambda cls, _id: payment))

    with runtime.sessions() as db:
        result = service.execute_payment('PAY-create-test', 'payer', db, user_id=1)
        assert token_service.get_balance_from_ledger(1, db) == 1500
        assert db.query(Usage).filter_by(transaction_type='purchase').count() == 1

    assert result['tokens_credited'] == 500
    [order] = _orders(runtime)
    assert order.status == 'credited'
