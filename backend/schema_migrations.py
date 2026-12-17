"""Ordered additive migrations for the supported SQLite deployment.

Run by init_db before serving traffic. Back up the database before upgrading.
Legacy numeric JWTs are intentionally invalidated; legacy API keys are revoked.
"""
import secrets
from sqlalchemy import inspect, text


def migrate(engine):
    if engine.dialect.name != "sqlite":
        raise RuntimeError("Schema upgrades currently support SQLite only")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS schema_versions (version INTEGER PRIMARY KEY)")
        # Seed before orphan cleanup or the first post-upgrade deletion. Retain
        # these high-water marks even if every row in an entity table is deleted.
        for table in ('users', 'executions', 'chat_sessions', 'chat_messages', 'chat_turns'):
            conn.execute(text(f'''
                INSERT INTO entity_sequences(name, last_id)
                VALUES (:name, COALESCE((SELECT MAX(id) FROM "{table}"), 0))
                ON CONFLICT(name) DO UPDATE SET last_id=MAX(last_id, excluded.last_id)
            '''), {'name': table})
        if not conn.execute(text("SELECT 1 FROM schema_versions WHERE version=1")).scalar():
            _migrate_v1(conn)
        if not conn.execute(text("SELECT 1 FROM schema_versions WHERE version=2")).scalar():
            _migrate_v2(conn)
        _ensure_versioned_columns(conn)
        # A brand-new table touches no existing rows, so an idempotent CREATE is enough and
        # needs no version row. init_db's create_all normally makes it first; this covers
        # callers that run migrate() against an older database on its own.
        conn.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS event_monitor_checks ("
            "ticker VARCHAR(32) NOT NULL PRIMARY KEY, "
            "last_checked_at DATETIME NOT NULL)"
        )
        # A nullable column with no backfill (NULL = no note yet) only needs to exist,
        # so a column check is enough and needs no version row either.
        sub_columns = {c['name'] for c in inspect(conn).get_columns('subscriptions')}
        if 'note' not in sub_columns:
            conn.exec_driver_sql("ALTER TABLE subscriptions ADD COLUMN note VARCHAR(500)")


def _ensure_versioned_columns(conn):
    # Production outage 2026-12-17: schema_versions held (1),(2) but users had no
    # password_changed_at, so _migrate_v2 was skipped and every login (email and
    # Google) failed with "no such column: users.password_changed_at". How v2 got
    # recorded without the column is unknown (likely an older branch run on that
    # database), so a recorded version is not trusted to mean its columns exist:
    # every column and unique index the version steps add is re-checked on each start.
    columns = {table: {c['name'] for c in inspect(conn).get_columns(table)}
               for table in ('users', 'api_keys', 'usage')}
    if 'auth_subject' not in columns['users']:
        conn.exec_driver_sql("ALTER TABLE users ADD COLUMN auth_subject VARCHAR(64)")
    # Tokens carry auth_subject, so a user without one could never sign in.
    for (user_id,) in conn.execute(text("SELECT id FROM users WHERE auth_subject IS NULL")).fetchall():
        conn.execute(text("UPDATE users SET auth_subject=:subject WHERE id=:id"),
                     {'subject': secrets.token_urlsafe(32), 'id': user_id})
    conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_auth_subject ON users(auth_subject)")
    if 'user_subject' not in columns['api_keys']:
        conn.exec_driver_sql("ALTER TABLE api_keys ADD COLUMN user_subject VARCHAR(64)")
        # Same rule as v1: keys with no bound subject cannot be safely attributed.
        conn.exec_driver_sql("UPDATE api_keys SET is_active=0 WHERE user_subject IS NULL")
    if 'operation_key' not in columns['usage']:
        conn.exec_driver_sql("ALTER TABLE usage ADD COLUMN operation_key VARCHAR(255)")
    conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_usage_operation_key ON usage(operation_key)")
    if 'password_changed_at' not in columns['users']:
        # Nullable, no backfill: NULL means "never changed", so existing tokens stay valid.
        conn.exec_driver_sql("ALTER TABLE users ADD COLUMN password_changed_at DATETIME")


def _migrate_v2(conn):
    # NULL for everyone: no one has changed a password under the new rule yet,
    # so every existing login token keeps working after the upgrade.
    columns = {c['name'] for c in inspect(conn).get_columns('users')}
    if 'password_changed_at' not in columns:
        conn.exec_driver_sql("ALTER TABLE users ADD COLUMN password_changed_at DATETIME")
    conn.exec_driver_sql("INSERT INTO schema_versions(version) VALUES (2)")


def _migrate_v1(conn):
    columns = {table: {c['name'] for c in inspect(conn).get_columns(table)}
               for table in ('users', 'api_keys', 'usage')}
    if 'auth_subject' not in columns['users']:
        conn.exec_driver_sql("ALTER TABLE users ADD COLUMN auth_subject VARCHAR(64)")
    for (user_id,) in conn.execute(text("SELECT id FROM users WHERE auth_subject IS NULL")):
        conn.execute(text("UPDATE users SET auth_subject=:subject WHERE id=:id"),
                     {'subject': secrets.token_urlsafe(32), 'id': user_id})
    conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_auth_subject ON users(auth_subject)")
    if 'user_subject' not in columns['api_keys']:
        conn.exec_driver_sql("ALTER TABLE api_keys ADD COLUMN user_subject VARCHAR(64)")
    # Unbound legacy keys cannot be safely attributed after historical ID reuse.
    conn.exec_driver_sql("UPDATE api_keys SET is_active=0 WHERE user_subject IS NULL")
    if 'operation_key' not in columns['usage']:
        conn.exec_driver_sql("ALTER TABLE usage ADD COLUMN operation_key VARCHAR(255)")
    conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_usage_operation_key ON usage(operation_key)")
    # Purge truly orphaned records left by old connections without FK enforcement.
    # Parent deletion cascades to their dependents now that enforcement is enabled.
    from database import Base
    for table in reversed(Base.metadata.sorted_tables):
        for fk in table.foreign_keys:
            parent = fk.column.table.name
            column = fk.parent.name
            predicate = f'"{column}" IS NOT NULL AND "{column}" NOT IN (SELECT "{fk.column.name}" FROM "{parent}")'
            if fk.ondelete == 'SET NULL':
                conn.exec_driver_sql(f'UPDATE "{table.name}" SET "{column}"=NULL WHERE {predicate}')
            else:
                conn.exec_driver_sql(f'DELETE FROM "{table.name}" WHERE {predicate}')
    conn.exec_driver_sql("INSERT INTO schema_versions(version) VALUES (1)")
