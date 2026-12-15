"""Input checks for POST /api/sync/major-stocks.

The route used to swallow any parse error and accept any analysis_date, so a
typo started every major ticker's paid analysis under a nonsense date, broken
JSON silently meant "today", and a JSON list crashed with a 500.
"""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from auth import create_access_token
from models.db_models import User
from routers import analyses

SYNC = '/api/sync/major-stocks'


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    engine = create_engine(f'sqlite:///{tmp_path}/sync.db', connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    db.add(User(id=1, email='admin@example.test', is_admin=True))
    db.commit()

    calls = []
    monkeypatch.setattr(analyses, 'get_missing_and_skipped',
                        lambda date: calls.append(('lookup', date)) or (['AAPL'], []))
    monkeypatch.setattr(analyses.app_services, 'get_analysis_service', lambda: object())
    monkeypatch.setattr(analyses, 'run_sync_major_tickers_background',
                        lambda date, _service: calls.append(('background', date)))

    app = FastAPI()
    app.include_router(analyses.router)

    def get_db():
        with factory() as session:
            yield session
    app.dependency_overrides[database.get_db] = get_db
    headers = {'Authorization': 'Bearer ' + create_access_token(db.get(User, 1).auth_subject),
               'Content-Type': 'application/json'}
    with patch.object(database, 'SessionLocal', factory), TestClient(app, raise_server_exceptions=False) as client:
        yield client, headers, calls
    db.close()
    engine.dispose()


@pytest.mark.parametrize('bad_date', ['not-a-date', 20261209, '2026-12-9', 'tomorrow'])
def test_bad_analysis_date_returns_422_and_starts_nothing(ctx, bad_date):
    client, headers, calls = ctx
    response = client.post(SYNC, headers=headers, json={'analysis_date': bad_date})
    assert response.status_code == 422, response.text
    assert response.json()['detail'] == 'analysis_date must be YYYY-MM-DD'
    assert calls == []


def test_json_list_body_returns_422_and_starts_nothing(ctx):
    client, headers, calls = ctx
    response = client.post(SYNC, headers=headers, content='[]')
    assert response.status_code == 422, response.text
    assert calls == []


def test_broken_json_returns_400_and_starts_nothing(ctx):
    client, headers, calls = ctx
    response = client.post(SYNC, headers=headers, content='{bad json')
    assert response.status_code == 400, response.text
    assert calls == []


@pytest.mark.parametrize('body', ['', '{}'])
def test_empty_body_or_empty_object_means_today(ctx, body):
    # The daily cron sends -d '{}'; that must keep running today's sync.
    client, headers, calls = ctx
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    response = client.post(SYNC, headers=headers, content=body)
    assert response.status_code == 200, response.text
    assert response.json()['date'] == today
    assert calls == [('lookup', today), ('background', today)]


def test_valid_date_is_used(ctx):
    client, headers, calls = ctx
    # A fixed date would answer 422: analysis_date must be today in UTC.
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    response = client.post(SYNC, headers=headers, json={'analysis_date': today})
    assert response.status_code == 200, response.text
    assert response.json() == {'date': today, 'triggered': ['AAPL'], 'skipped': []}
    assert calls == [('lookup', today), ('background', today)]
