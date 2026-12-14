"""Viewer rewards: token_service.record_view must not pay for self-views, past the
per-report cap, or after the reward window, and must ignore missing runs."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from models.db_models import Execution, ReportView, Usage, User
from services import token_service


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path}/views.db', connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add_all([User(id=1, email='creator@example.test'), User(id=2, email='viewer@example.test')])
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _run(db, earned_tokens=0, created_at=None):
    ex = Execution(execution_type='ticker', subject_type='ticker', subject_id='AAPL', creator_id=1,
                   status='completed', earned_tokens=earned_tokens,
                   created_at=created_at or datetime.utcnow())
    db.add(ex)
    db.commit()
    return ex.id


def _rewards(db):
    return db.query(Usage).filter_by(transaction_type='view_reward').count()


def test_new_viewer_on_fresh_run_is_rewarded(db):
    # Baseline so the "no reward" tests below cannot pass just because rewards never happen.
    run = _run(db)
    assert token_service.record_view(run, 2, db) is True
    assert _rewards(db) == 1
    assert db.get(Execution, run).earned_tokens == 1


def test_creator_viewing_own_run_records_view_without_reward(db):
    run = _run(db)
    before = token_service.get_balance(1, db)
    assert token_service.record_view(run, 1, db) is True
    assert db.query(ReportView).filter_by(execution_id=run, viewer_id=1).count() == 1
    assert token_service.get_balance(1, db) == before
    assert _rewards(db) == 0
    db.expire_all()
    assert db.get(Execution, run).earned_tokens == 0


def test_run_at_reward_cap_gives_no_view_reward(db):
    run = _run(db, earned_tokens=token_service.MAX_REWARD_PER_REPORT)
    assert token_service.MAX_REWARD_PER_REPORT == 400
    assert token_service.record_view(run, 2, db) is True
    assert _rewards(db) == 0
    db.expire_all()
    assert db.get(Execution, run).earned_tokens == 400


def test_run_older_than_reward_window_gives_no_view_reward(db):
    run = _run(db, created_at=datetime.utcnow() - timedelta(days=15))
    assert token_service.REWARD_WINDOW_DAYS == 14
    assert token_service.record_view(run, 2, db) is True
    assert _rewards(db) == 0
    db.expire_all()
    assert db.get(Execution, run).earned_tokens == 0


def test_missing_run_returns_false_and_records_nothing(db):
    assert token_service.record_view(999, 2, db) is False
    assert db.query(ReportView).count() == 0
    assert _rewards(db) == 0


# --- GET /api/tickers/{ticker}/reports/{run_id}: SKILL.md says opening an older
# report by run id records a view for creator rewards; it used to record nothing.

@pytest.fixture
def make_client(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from auth import get_current_user_optional
    from database import get_db
    from models.db_models import Report
    from routers import tickers
    from services import report_service

    engine = create_engine(f'sqlite:///{tmp_path}/route.db', connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(report_service, 'SessionLocal', sessions)

    db = sessions()
    db.add_all([User(id=1, email='creator@example.test'), User(id=2, email='viewer@example.test')])
    db.commit()
    for ex_id, status in ((1, 'completed'), (2, 'failed')):
        db.add(Execution(id=ex_id, execution_type='ticker', subject_type='ticker', subject_id='AAPL',
                         creator_id=1, status=status, created_at=datetime.utcnow()))
        db.add(Report(execution_id=ex_id, report_type='market_report', content='AAPL market view'))
    db.commit()
    db.close()

    svc = report_service.ReportService()
    gateway = SimpleNamespace(
        get_analysis_run_for_date=svc.get_analysis_run_for_date,
        get_reports_with_scores=svc.get_reports_with_scores,
    )
    monkeypatch.setattr(tickers, 'get_data_gateway', lambda: gateway)

    def _db():
        session = sessions()
        try:
            yield session
        finally:
            session.close()

    def _open(user, run_id=1):
        app = FastAPI()
        app.include_router(tickers.router)
        app.dependency_overrides[get_current_user_optional] = lambda: user
        app.dependency_overrides[get_db] = _db
        return TestClient(app).get(f'{tickers.router.prefix}/AAPL/reports/{run_id}')

    def _state():
        s = sessions()
        try:
            return (s.query(ReportView).count(),
                    s.query(Usage).filter_by(transaction_type='view_reward').count(),
                    s.get(Execution, 1).earned_tokens)
        finally:
            s.close()

    _open.state = _state
    return _open


VIEWER = type('U', (), {'id': 2, 'is_admin': False})()
CREATOR = type('U', (), {'id': 1, 'is_admin': False})()
ADMIN = type('U', (), {'id': 2, 'is_admin': True})()


def test_opening_old_report_by_run_id_rewards_creator_once(make_client):
    assert make_client(VIEWER).status_code == 200
    assert make_client.state() == (1, 1, 1)
    # One view per user per report: a second open pays nothing more.
    assert make_client(VIEWER).status_code == 200
    assert make_client.state() == (1, 1, 1)


def test_creator_opening_own_report_by_run_id_pays_nothing(make_client):
    assert make_client(CREATOR).status_code == 200
    views, rewards, earned = make_client.state()
    assert (rewards, earned) == (0, 0)


def test_logged_out_open_by_run_id_records_nothing(make_client):
    assert make_client(None).status_code == 200
    assert make_client.state() == (0, 0, 0)


def test_admin_opening_unfinished_run_records_nothing(make_client):
    assert make_client(ADMIN, run_id=2).status_code == 200
    assert make_client.state()[:2] == (0, 0)
