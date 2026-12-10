"""DELETE /api/auth/account refuses while the user's work is still running, like admin delete.

Without the guard the cascade removed a running Execution, its AnalysisJob
one-run lock and running ChatTurn rows while the worker kept paying for LLM
calls. Foreign keys are on (database._set_sqlite_pragmas), so the cascade is real.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from auth import create_access_token
from models.db_models import AnalysisJob, ChatSession, ChatTurn, Execution, User
from routers import users


@pytest.fixture
def ctx(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    event.listen(engine, "connect", database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        # Google-only users (no password), so the request needs no password.
        db.add_all([User(id=1, email="admin@example.test", is_admin=True),
                    User(id=2, email="user@example.test")])
        db.commit()
        subjects = {u.id: u.auth_subject for u in db.query(User).all()}

    def get_db():
        with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(users.router)
    app.dependency_overrides[database.get_db] = get_db
    client = TestClient(app)

    def delete(user_id):
        headers = {"Authorization": "Bearer " + create_access_token(subjects[user_id])}
        return client.request("DELETE", "/api/auth/account", json={}, headers=headers)

    yield sessions, delete
    engine.dispose()


def _execution(db, status):
    ex = Execution(execution_type="ticker", subject_type="ticker", subject_id="AAPL",
                   creator_id=2, status=status)
    db.add(ex)
    db.flush()
    return ex


def test_running_analysis_refuses_and_keeps_everything(ctx):
    sessions, delete = ctx
    with sessions() as db:
        run = _execution(db, "running").id
        db.add(AnalysisJob(execution_id=run, active_key="2:AAPL", parameters_json="{}"))
        db.commit()
    resp = delete(2)
    assert resp.status_code == 409
    assert "your account" in resp.json()["detail"]
    with sessions() as db:
        assert db.get(User, 2) is not None
        assert db.get(Execution, run) is not None
        assert db.get(AnalysisJob, run).active_key == "2:AAPL"


def test_finished_execution_with_held_lock_refuses(ctx):
    sessions, delete = ctx
    with sessions() as db:
        run = _execution(db, "completed").id
        db.add(AnalysisJob(execution_id=run, active_key="2:AAPL", parameters_json="{}"))
        db.commit()
    assert delete(2).status_code == 409
    with sessions() as db:
        assert db.get(User, 2) is not None


def test_running_chat_refuses(ctx):
    sessions, delete = ctx
    with sessions() as db:
        chat = ChatSession(user_id=2)
        db.add(chat)
        db.flush()
        db.add(ChatTurn(session_id=chat.id, user_id=2, status="running"))
        db.commit()
    resp = delete(2)
    assert resp.status_code == 409
    assert "your active chat" in resp.json()["detail"]
    with sessions() as db:
        assert db.get(User, 2) is not None
        assert db.query(ChatTurn).filter_by(user_id=2, status="running").count() == 1


def test_last_admin_refuses(ctx):
    sessions, delete = ctx
    resp = delete(1)
    assert resp.status_code == 409
    assert "last administrator" in resp.json()["detail"]
    with sessions() as db:
        assert db.get(User, 1) is not None


def test_only_finished_work_is_deleted_as_before(ctx):
    sessions, delete = ctx
    with sessions() as db:
        done = _execution(db, "completed").id
        failed = _execution(db, "failed").id
        db.add(AnalysisJob(execution_id=done, active_key=None, parameters_json="{}"))
        chat = ChatSession(user_id=2)
        db.add(chat)
        db.flush()
        db.add(ChatTurn(session_id=chat.id, user_id=2, status="completed"))
        db.commit()
    assert delete(2).status_code == 204
    with sessions() as db:
        assert db.get(User, 2) is None
        assert db.get(Execution, done) is None
        assert db.get(Execution, failed) is None
        assert db.query(ChatTurn).count() == 0
        assert db.get(User, 1) is not None
