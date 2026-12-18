"""DELETE /api/digest/briefs/{id} must not lose the user's brief tokens.

Every refund path (token_service._refund_failed_execution and the
execution_recovery sweep) needs the Execution row. Before this, deleting a
running brief, or a failed one whose refund wasn't written yet, removed the row
and the 20 tokens never came back (1000 -> 980 -> still 980 after it failed).
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database
from auth import get_current_user
from database import Base
from models.db_models import Execution, Usage, User
from routers import digest as digest_router
from services import token_service

USER = 1


@pytest.fixture
def SessionLocal(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'briefs.sqlite'}",
                           connect_args={"check_same_thread": False})
    Session = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = Session()
    db.add(User(id=USER, email="u@example.com", hashed_password="x", token_balance=1000))
    db.commit()
    db.close()
    yield Session
    engine.dispose()


def _client(Session) -> TestClient:
    app = FastAPI()
    app.include_router(digest_router.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=USER, email="u@example.com")

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[database.get_db] = _get_db
    return TestClient(app)


def _charged_brief(Session) -> int:
    db = Session()
    try:
        assert token_service.get_balance(USER, db) == 1000
        ok, ex_id = token_service.deduct_for_digest(USER, f"{USER}:2026-12-18", db)
        assert ok and ex_id
        assert token_service.get_balance(USER, db) == 980
        return ex_id
    finally:
        db.close()


def _set_status(Session, ex_id: int, status: str) -> None:
    db = Session()
    try:
        db.query(Execution).filter_by(id=ex_id).update({"status": status})
        db.commit()
    finally:
        db.close()


def _balance(Session) -> int:
    db = Session()
    try:
        return token_service.get_balance(USER, db)
    finally:
        db.close()


def _refund_rows(Session, ex_id: int) -> int:
    db = Session()
    try:
        return db.query(Usage).filter_by(related_entity_type="execution", related_entity_id=ex_id,
                                         transaction_type="refund").count()
    finally:
        db.close()


def _exists(Session, ex_id: int) -> bool:
    db = Session()
    try:
        return db.query(Execution).filter_by(id=ex_id).first() is not None
    finally:
        db.close()


def test_running_brief_is_kept_and_can_still_be_refunded(SessionLocal):
    ex_id = _charged_brief(SessionLocal)
    r = _client(SessionLocal).delete(f"/api/digest/briefs/{ex_id}")
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "This brief is still being made. Wait for it to finish, then delete it."
    assert _exists(SessionLocal, ex_id)
    assert _balance(SessionLocal) == 980

    _set_status(SessionLocal, ex_id, "failed")
    db = SessionLocal()
    try:
        assert token_service.refund_for_failed_digest(ex_id, db) is True
    finally:
        db.close()
    assert _balance(SessionLocal) == 1000


def test_failed_unrefunded_brief_is_refunded_then_deleted(SessionLocal):
    ex_id = _charged_brief(SessionLocal)
    _set_status(SessionLocal, ex_id, "failed")
    r = _client(SessionLocal).delete(f"/api/digest/briefs/{ex_id}")
    assert r.status_code == 204, r.text
    assert _balance(SessionLocal) == 1000
    assert _refund_rows(SessionLocal, ex_id) == 1
    assert not _exists(SessionLocal, ex_id)


def test_failed_already_refunded_brief_is_not_refunded_twice(SessionLocal):
    ex_id = _charged_brief(SessionLocal)
    _set_status(SessionLocal, ex_id, "failed")
    db = SessionLocal()
    try:
        assert token_service.refund_for_failed_digest(ex_id, db) is True
    finally:
        db.close()
    r = _client(SessionLocal).delete(f"/api/digest/briefs/{ex_id}")
    assert r.status_code == 204, r.text
    assert _balance(SessionLocal) == 1000
    assert _refund_rows(SessionLocal, ex_id) == 1
    assert not _exists(SessionLocal, ex_id)


def test_completed_brief_is_deleted_without_refund(SessionLocal):
    ex_id = _charged_brief(SessionLocal)
    _set_status(SessionLocal, ex_id, "completed")
    r = _client(SessionLocal).delete(f"/api/digest/briefs/{ex_id}")
    assert r.status_code == 204, r.text
    assert _balance(SessionLocal) == 980
    assert _refund_rows(SessionLocal, ex_id) == 0
    assert not _exists(SessionLocal, ex_id)


def test_delete_route_documents_409():
    app = FastAPI()
    app.include_router(digest_router.router)
    op = app.openapi()["paths"]["/api/digest/briefs/{execution_id}"]["delete"]
    assert "409" in op["responses"]
    assert "404" in op["responses"]
