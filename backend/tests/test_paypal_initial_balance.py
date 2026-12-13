"""A first-ever PayPal purchase must keep the 1000 sign-up tokens.

Sign-up writes no ledger row; the starting tokens sit in User.token_balance
until ensure_user_balance copies them into the ledger, which it only does while
the ledger is empty. If the purchase row arrived first (API-only use, or
reconcile_payments for a user who never loaded /api/me), those 1000 were lost
and buying 500 left 500 instead of 1500.
"""
from types import SimpleNamespace

import pytest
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
    monkeypatch.setattr(database, 'SessionLocal', sessions)
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_ID', 'test-client')
    monkeypatch.setattr(service, 'PAYPAL_CLIENT_SECRET', 'test-secret')
    with sessions() as db:
        db.add(User(id=1, email='buyer@example.invalid', token_balance=1000))
        db.commit()
        db.add(PaymentOrder(payment_id='PAY-first', user_id=1, package_id='starter',
                            tokens=500, amount='5.00', status='created'))
        db.commit()
        subject = db.get(User, 1).auth_subject
        assert db.query(Usage).filter_by(user_id=1).count() == 0
    payment = SimpleNamespace(id='PAY-first', state='approved', transactions=[SimpleNamespace(
        custom=f'{subject}:starter:500', amount=SimpleNamespace(total='5.00', currency='USD'),
        related_resources=[SimpleNamespace(sale=SimpleNamespace(
            id='SALE-first', state='completed', amount=SimpleNamespace(total='5.00', currency='USD')))])])
    monkeypatch.setattr(service.paypalrestsdk.Payment, 'find', lambda _id: payment)
    yield sessions
    engine.dispose()


def _ledger_types(sessions):
    with sessions() as db:
        return sorted(u.transaction_type for u in db.query(Usage).filter_by(user_id=1))


def test_execute_payment_as_first_ledger_row_keeps_signup_tokens(runtime):
    with runtime() as db:
        service.execute_payment('PAY-first', 'payer', db, user_id=1)
    with runtime() as db:
        assert token_service.get_balance(1, db) == 1500
    assert _ledger_types(runtime) == ['initial_balance', 'purchase']


def test_reconcile_as_first_ledger_row_keeps_signup_tokens(runtime):
    service.reconcile_payments()
    with runtime() as db:
        assert db.get(PaymentOrder, 'PAY-first').status == 'credited'
        assert token_service.get_balance(1, db) == 1500
    assert _ledger_types(runtime) == ['initial_balance', 'purchase']


def test_user_with_ledger_rows_gets_no_second_initial_balance(runtime):
    with runtime() as db:
        # e.g. the user loaded /api/me once, then spent 200.
        token_service.ensure_user_balance(1, db)
        token_service.record_transaction(1, -200, 'deduction', db, description='spent')
    with runtime() as db:
        service.execute_payment('PAY-first', 'payer', db, user_id=1)
    with runtime() as db:
        assert token_service.get_balance(1, db) == 1300
    assert _ledger_types(runtime).count('initial_balance') == 1
