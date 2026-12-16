"""The own-account 409 for a running analysis must not tell users to stop it.

Users have no stop route (only the admin one exists), so "Stop this analysis"
sent them looking for something they cannot do. The OpenAPI example must show
the same text the route really returns.
"""
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from auth import create_access_token
from models.db_models import AnalysisJob, Execution, User
from routers import users


def test_queued_execution_409_says_wait_and_matches_openapi(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.sqlite'}", connect_args={"check_same_thread": False})
    event.listen(engine, "connect", database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        db.add(User(id=2, email="user@example.test"))
        db.flush()
        ex = Execution(execution_type="ticker", subject_type="ticker", subject_id="AAPL",
                       creator_id=2, status="queued")
        db.add(ex)
        db.flush()
        db.add(AnalysisJob(execution_id=ex.id, active_key="2:AAPL", parameters_json="{}"))
        db.commit()
        subject = db.get(User, 2).auth_subject

    def get_db():
        with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(users.router)
    app.dependency_overrides[database.get_db] = get_db
    client = TestClient(app)
    try:
        headers = {"Authorization": "Bearer " + create_access_token(subject)}
        resp = client.request("DELETE", "/api/auth/account", json={}, headers=headers)
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert "stop" not in detail.lower()
        assert detail == "One of your analyses is still running. Wait for it to finish, then delete your account."

        spec = client.get("/openapi.json").json()
        example = spec["paths"]["/api/auth/account"]["delete"]["responses"]["409"][
            "content"]["application/json"]["example"]
        assert example == {"detail": detail}
        with sessions() as db:
            assert db.get(User, 2) is not None
    finally:
        engine.dispose()
