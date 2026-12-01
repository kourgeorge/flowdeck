"""reconcile_failed_charges: one bad row never blocks the rest; refunds happen once."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import database
from models.db_models import Execution, Usage, User
from services import execution_recovery, token_service


@pytest.fixture
def sessions(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    database.Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr(database, 'SessionLocal', maker)
    with maker() as db:
        db.add(User(id=1, email='a@example.invalid'))
        db.commit()
        token_service.record_transaction(1, 1000, 'initial_balance', db)
    yield maker
    engine.dispose()


def _paid_run(maker, kind, status='failed', age_days=0):
    with maker() as db:
        if kind == 'ticker':
            ok, run_id = token_service.deduct_for_analysis(1, 'TEST', db)
        else:
            ok, run_id = token_service.deduct_for_digest(1, f'1:2026-01-0{age_days + 1}', db)
        assert ok
        run = db.get(Execution, run_id)
        run.status = status
        run.created_at = datetime.utcnow() - timedelta(days=age_days)
        db.commit()
    return run_id


def _refunds(maker, run_id=None):
    with maker() as db:
        q = db.query(Usage).filter_by(transaction_type='refund')
        if run_id is not None:
            q = q.filter_by(related_entity_id=run_id)
        return q.count()


def _balance(maker):
    with maker() as db:
        return token_service.get_balance_from_ledger(1, db)


def test_failing_refund_does_not_block_later_rows(sessions, monkeypatch):
    first = _paid_run(sessions, 'ticker')
    digest = _paid_run(sessions, 'daily_digest')
    third = _paid_run(sessions, 'ticker')
    real = token_service.refund_for_failed_execution

    def flaky(run_id, db):
        if run_id == first:
            raise RuntimeError('db broke')
        return real(run_id, db)

    monkeypatch.setattr(token_service, 'refund_for_failed_execution', flaky)
    execution_recovery.reconcile_failed_charges()
    assert _refunds(sessions, first) == 0
    assert _refunds(sessions, digest) == 1
    assert _refunds(sessions, third) == 1


def test_failing_row_is_logged_with_run_id(sessions, monkeypatch, caplog):
    run_id = _paid_run(sessions, 'ticker')
    monkeypatch.setattr(token_service, 'refund_for_failed_execution',
                        lambda *_: (_ for _ in ()).throw(RuntimeError('boom')))
    execution_recovery.reconcile_failed_charges()
    assert any(str(run_id) in r.getMessage() for r in caplog.records)


def test_failed_row_is_retried_on_next_pass(sessions, monkeypatch):
    run_id = _paid_run(sessions, 'ticker')
    real = token_service.refund_for_failed_execution
    monkeypatch.setattr(token_service, 'refund_for_failed_execution',
                        lambda *_: (_ for _ in ()).throw(RuntimeError('boom')))
    execution_recovery.reconcile_failed_charges()
    monkeypatch.setattr(token_service, 'refund_for_failed_execution', real)
    execution_recovery.reconcile_failed_charges()
    assert _refunds(sessions, run_id) == 1


def test_running_twice_credits_user_once(sessions):
    run_id = _paid_run(sessions, 'ticker')
    before = _balance(sessions)
    execution_recovery.reconcile_failed_charges()
    execution_recovery.reconcile_failed_charges()
    assert _refunds(sessions, run_id) == 1
    assert _balance(sessions) > before


@pytest.mark.parametrize('status', ['done', 'running', 'completed', 'queued'])
def test_non_failed_run_is_never_refunded(sessions, status):
    run_id = _paid_run(sessions, 'ticker', status=status)
    before = _balance(sessions)
    execution_recovery.reconcile_failed_charges()
    assert _refunds(sessions, run_id) == 0
    assert _balance(sessions) == before


def test_failure_older_than_window_is_not_loaded(sessions, monkeypatch):
    old = _paid_run(sessions, 'ticker', age_days=8)
    recent = _paid_run(sessions, 'ticker', age_days=1)
    seen = []
    real = token_service.refund_for_failed_execution
    monkeypatch.setattr(token_service, 'refund_for_failed_execution',
                        lambda run_id, db: seen.append(run_id) or real(run_id, db))
    execution_recovery.reconcile_failed_charges()
    assert seen == [recent]
    assert _refunds(sessions, old) == 0


def test_already_refunded_run_is_not_reloaded(sessions, monkeypatch):
    run_id = _paid_run(sessions, 'ticker')
    execution_recovery.reconcile_failed_charges()
    seen = []
    monkeypatch.setattr(token_service, 'refund_for_failed_execution',
                        lambda rid, db: seen.append(rid))
    execution_recovery.reconcile_failed_charges()
    assert seen == [] and _refunds(sessions, run_id) == 1


def test_empty_table_is_a_no_op(sessions):
    execution_recovery.reconcile_failed_charges()
    assert _refunds(sessions) == 0
