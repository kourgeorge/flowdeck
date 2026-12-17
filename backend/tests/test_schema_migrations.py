"""A recorded schema version must never hide a missing column.

Production outage 2026-12-17: schema_versions held (1),(2) but users had no
password_changed_at, so migrate() skipped _migrate_v2 and every login failed
with "no such column: users.password_changed_at".
"""
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from database import Base
from models.db_models import User
from schema_migrations import migrate


def _drop_column(conn, table, column):
    # SQLite cannot DROP a UNIQUE column, so rebuild the table without it.
    # Plain test engine: foreign keys are off, so the rebuild breaks nothing.
    keep = [c['name'] for c in inspect(conn).get_columns(table) if c['name'] != column]
    cols = ", ".join(f'"{c}"' for c in keep)
    conn.exec_driver_sql(f'CREATE TABLE "{table}_rebuild" AS SELECT {cols} FROM "{table}"')
    conn.exec_driver_sql(f'DROP TABLE "{table}"')
    conn.exec_driver_sql(f'ALTER TABLE "{table}_rebuild" RENAME TO "{table}"')


def _recorded_db(tmp_path, drop):
    engine = create_engine(f"sqlite:///{tmp_path / 'prod.sqlite'}")
    Base.metadata.create_all(engine)
    with engine.begin() as c:
        c.exec_driver_sql("INSERT INTO users (id, auth_subject, email, token_balance, is_admin, created_at, updated_at) "
                          "VALUES (1, 'subject-subject-subject-subject-1', 'x@example.invalid', 0, 0, '2026-01-01', '2026-01-01')")
        for table, column in drop:
            _drop_column(c, table, column)
        c.exec_driver_sql("CREATE TABLE schema_versions (version INTEGER PRIMARY KEY)")
        c.exec_driver_sql("INSERT INTO schema_versions VALUES (1), (2)")
    return engine


def _columns(engine, table):
    with engine.connect() as c:
        return {col['name'] for col in inspect(c).get_columns(table)}


def test_recorded_v2_without_password_changed_at_gets_the_column(tmp_path):
    engine = _recorded_db(tmp_path, [('users', 'password_changed_at')])
    assert 'password_changed_at' not in _columns(engine, 'users')

    migrate(engine)

    assert 'password_changed_at' in _columns(engine, 'users')
    session = sessionmaker(bind=engine)()
    try:
        user = session.query(User).filter(User.email == 'x@example.invalid').one()
        assert user.password_changed_at is None
        assert user.auth_subject == 'subject-subject-subject-subject-1'
    finally:
        session.close()
    engine.dispose()


def test_recorded_v1_columns_are_restored_too(tmp_path):
    engine = _recorded_db(tmp_path, [('users', 'auth_subject'), ('users', 'password_changed_at'),
                                     ('api_keys', 'user_subject'), ('usage', 'operation_key')])

    migrate(engine)

    assert {'auth_subject', 'password_changed_at'} <= _columns(engine, 'users')
    assert 'user_subject' in _columns(engine, 'api_keys')
    assert 'operation_key' in _columns(engine, 'usage')
    with engine.connect() as c:
        indexes = {ix['name'] for ix in inspect(c).get_indexes('users')}
        assert 'uq_users_auth_subject' in indexes
        assert {ix['name'] for ix in inspect(c).get_indexes('usage')} >= {'uq_usage_operation_key'}
        # Tokens carry auth_subject, so the existing user must get one.
        subject = c.exec_driver_sql("SELECT auth_subject FROM users WHERE id=1").scalar()
        assert subject
    session = sessionmaker(bind=engine)()
    try:
        assert session.query(User).count() == 1
    finally:
        session.close()
    engine.dispose()


def test_migrate_twice_is_a_no_op(tmp_path):
    engine = _recorded_db(tmp_path, [('users', 'password_changed_at')])
    migrate(engine)
    with engine.connect() as c:
        before = c.exec_driver_sql("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        rows_before = c.exec_driver_sql("SELECT * FROM users").fetchall()

    migrate(engine)

    with engine.connect() as c:
        assert c.exec_driver_sql("SELECT sql FROM sqlite_master ORDER BY name").fetchall() == before
        assert c.exec_driver_sql("SELECT * FROM users").fetchall() == rows_before
        assert c.exec_driver_sql("SELECT version FROM schema_versions ORDER BY version").fetchall() == [(1,), (2,)]
    engine.dispose()
