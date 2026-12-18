"""row_locks must issue the exact no-op write that serializes charges and refunds."""

import sqlite3

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from services.row_locks import lock_execution_row, lock_user_row


def _session(url="sqlite://"):
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE executions (id INTEGER PRIMARY KEY)"))
        conn.execute(text("INSERT INTO users (id) VALUES (7)"))
        conn.execute(text("INSERT INTO executions (id) VALUES (9)"))
    return engine, sessionmaker(bind=engine)()


def test_helpers_issue_the_exact_lock_sql():
    engine, db = _session()
    seen = []
    event.listen(engine, "before_cursor_execute",
                 lambda conn, cur, stmt, params, ctx, many: seen.append((stmt, params)))
    lock_user_row(db, 7)
    lock_execution_row(db, 9)
    db.rollback()
    assert seen == [
        ("UPDATE users SET id=id WHERE id=?", (7,)),
        ("UPDATE executions SET id=id WHERE id=?", (9,)),
    ]


def test_user_lock_blocks_a_second_writer_until_rollback(tmp_path):
    # In-memory SQLite can't be shared with a second connection, so use a temp file.
    path = tmp_path / "locks.sqlite"
    _, db = _session(f"sqlite:///{path}")
    lock_user_row(db, 7)
    other = sqlite3.connect(path, timeout=0)
    try:
        try:
            other.execute("UPDATE executions SET id=id WHERE id=9")
            blocked = False
        except sqlite3.OperationalError as exc:
            blocked = "locked" in str(exc)
        assert blocked
        db.rollback()
        other.execute("UPDATE executions SET id=id WHERE id=9")
        other.commit()
    finally:
        other.close()
        db.close()
