"""Admin read-only view of the morning watchlist update records."""
import json
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import database
from auth import create_access_token
from models.db_models import User, WatchlistUpdate
from routers import admin

URL = '/api/admin/watchlist-updates'


@pytest.fixture
def ctx(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path}/wl.db', connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database._set_sqlite_pragmas)
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    db.add_all([User(id=1, email='admin@example.test', is_admin=True),
                User(id=2, email='ann@example.test'), User(id=3, email='bob@example.test')])
    article = {'headline': 'Chips slide', 'introduction': 'x', 'sections': [], 'watch_next': 'y',
               'sources': [{'title': 'T', 'url': 'https://e.test/a'}]}
    db.add_all([
        WatchlistUpdate(user_id=2, local_date='2026-11-28', status='sent', attempts=1,
                        moves_json=json.dumps([{'ticker': 'SOXX', 'change_percent': -8.2}]),
                        article_json=json.dumps(article), sent_at=datetime(2026, 11, 28, 8, 1)),
        WatchlistUpdate(user_id=2, local_date='2026-11-29', status='failed', attempts=3,
                        error_message='boom'),
        WatchlistUpdate(user_id=3, local_date='2026-11-29', status='skipped', attempts=1,
                        article_json='{broken'),
    ])
    db.commit()
    app = FastAPI()
    app.include_router(admin.router)

    def get_db():
        with factory() as session:
            yield session
    app.dependency_overrides[database.get_db] = get_db
    h = lambda uid: {'Authorization': 'Bearer ' + create_access_token(db.get(User, uid).auth_subject)}
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, h(1), h(2)
    db.close()
    engine.dispose()


def test_lists_newest_first_with_details(ctx):
    client, admin_h, _ = ctx
    body = client.get(URL, headers=admin_h).json()
    assert body['total'] == 3
    assert [u['local_date'] for u in body['updates']] == ['2026-11-29', '2026-11-29', '2026-11-28']
    sent = body['updates'][2]
    assert sent['email'] == 'ann@example.test' and sent['moves'][0]['ticker'] == 'SOXX'
    assert sent['article']['headline'] == 'Chips slide' and sent['sent_at']
    assert body['updates'][1]['error_message'] == 'boom'
    assert body['updates'][0]['article'] is None  # corrupt JSON does not break the list


def test_filters_and_paging(ctx):
    client, admin_h, _ = ctx
    assert client.get(URL, headers=admin_h, params={'status': 'failed'}).json()['total'] == 1
    assert client.get(URL, headers=admin_h, params={'date': '2026-11-28'}).json()['total'] == 1
    assert client.get(URL, headers=admin_h, params={'user': 'bob'}).json()['total'] == 1
    assert client.get(URL, headers=admin_h, params={'user': '2'}).json()['total'] == 2
    page = client.get(URL, headers=admin_h, params={'limit': 1, 'offset': 2}).json()
    assert page['total'] == 3 and len(page['updates']) == 1


def test_odd_user_filters_do_not_crash(ctx):
    client, admin_h, _ = ctx
    for odd in ['²', '①', '9' * 200, 'a_b', '100%']:
        r = client.get(URL, headers=admin_h, params={'user': odd})
        assert r.status_code == 200, odd
        assert r.json()['total'] == 0, odd
    # % and _ are literal: "_" must not match every email char
    assert client.get(URL, headers=admin_h, params={'user': 'a_n'}).json()['total'] == 0
    assert client.get(URL, headers=admin_h, params={'user': 'ann@'}).json()['total'] == 2


def test_empty_result(ctx):
    client, admin_h, _ = ctx
    body = client.get(URL, headers=admin_h, params={'status': 'sending'}).json()
    assert body == {'updates': [], 'total': 0}


def test_rejects_anonymous_and_non_admin(ctx):
    client, _, user_h = ctx
    assert client.get(URL).status_code == 401
    assert client.get(URL, headers=user_h).status_code == 403
