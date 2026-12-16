"""GET/PATCH /api/me/investor-profile against a real (temp) SQLite database.

update_profile used to reset onboarding_completed_at on every save, so saving
AI memory moved the date the user finished onboarding, and clearing a required
field blanked it. The date now stays at the first completion.
"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
from auth import get_current_user
from database import Base
from models.db_models import User, UserProfile
from routers import me

REQUIRED = {
    "persona_type": "investor",
    "risk_tolerance": "moderate",
    "time_horizon": "long_term",
    "primary_goal": "income",
}


@pytest.fixture
def env(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'profile.sqlite'}")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    with Session() as s:
        s.add(User(id=7, email="p@example.com"))
        s.commit()

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(me.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    app.dependency_overrides[database.get_db] = _get_db
    yield TestClient(app), Session
    engine.dispose()


def test_get_with_no_profile_row_is_200_and_incomplete(env):
    client, Session = env
    r = client.get("/api/me/investor-profile")
    assert r.status_code == 200
    assert r.json()["has_completed_investor_profile"] is False
    assert r.json()["onboarding_completed_at"] is None


def test_invalid_choice_is_400_and_saves_nothing(env):
    client, Session = env
    assert client.patch("/api/me/investor-profile", json=REQUIRED).status_code == 200
    before = client.get("/api/me/investor-profile").json()

    r = client.patch(
        "/api/me/investor-profile",
        json={"persona_type": "trader", "risk_tolerance": "yolo"},
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "Invalid risk_tolerance"
    assert client.get("/api/me/investor-profile").json() == before


def test_editing_memory_keeps_onboarding_date(env):
    client, Session = env
    first = client.patch("/api/me/investor-profile", json=REQUIRED).json()
    assert first["has_completed_investor_profile"] is True
    assert first["onboarding_completed_at"] is not None

    after = client.patch("/api/me/investor-profile", json={"ai_memory_text": "x"}).json()
    assert after["onboarding_completed_at"] == first["onboarding_completed_at"]
    assert after["ai_memory_text"] == "x"


def test_clearing_a_required_field_keeps_onboarding_date(env):
    client, Session = env
    first = client.patch("/api/me/investor-profile", json=REQUIRED).json()

    cleared = client.patch("/api/me/investor-profile", json={"primary_goal": None}).json()
    assert cleared["has_completed_investor_profile"] is False
    assert cleared["onboarding_completed_at"] == first["onboarding_completed_at"]

    refilled = client.patch("/api/me/investor-profile", json={"primary_goal": "income"}).json()
    assert refilled["has_completed_investor_profile"] is True
    assert refilled["onboarding_completed_at"] == first["onboarding_completed_at"]


def test_memory_is_capped_at_4000_chars(env):
    client, Session = env
    r = client.patch("/api/me/investor-profile", json={"ai_memory_text": "a" * 5000})
    assert r.status_code == 200
    assert len(r.json()["ai_memory_text"]) == 4000
    with Session() as s:
        stored = s.query(UserProfile).filter(UserProfile.user_id == 7).one()
        assert len(stored.ai_memory_text) == 4000


def test_goals_are_deduplicated_and_blanks_dropped(env):
    client, Session = env
    r = client.patch("/api/me/investor-profile", json={"goals": ["Income", "income", " "]})
    assert r.status_code == 200
    assert r.json()["goals"] == ["Income"]
