"""GET /api/me carries the run prices, so the ticker page can show the cost before the click.

Users used to learn that an analysis costs 200 tokens only from the 402 after
clicking "Run Fresh Analysis". The numbers must be the ones the charge uses.
"""

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

import database
from auth import get_current_user
from routers import me
from services import token_service


def _client(monkeypatch, balance=150):
    monkeypatch.setattr(token_service, "get_balance", lambda user_id, db: balance)
    app = FastAPI()
    app.include_router(me.router)
    user = SimpleNamespace(id=7, email="p@example.com", name=None, is_admin=False,
                           hashed_password="x", profile=None)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[database.get_db] = lambda: None
    return TestClient(app)


def test_me_returns_the_charged_prices(monkeypatch):
    r = _client(monkeypatch).get("/api/me")
    assert r.status_code == 200
    body = r.json()
    assert body["analysis_cost"] == token_service.COST_PER_ANALYSIS
    assert body["brief_cost"] == token_service.COST_PER_DIGEST
    assert body["token_balance"] == 150


def test_me_prices_follow_the_constants(monkeypatch):
    # The field defaults are read when the model is built, so a changed price
    # needs a restart, but the route must never hard-code its own copy.
    assert me.MeResponse.model_fields["analysis_cost"].default == token_service.COST_PER_ANALYSIS
    assert me.MeResponse.model_fields["brief_cost"].default == token_service.COST_PER_DIGEST
