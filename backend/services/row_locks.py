"""Row locks that serialize token charges, refunds and deletes per user or execution.

SQLite ignores SELECT ... FOR UPDATE, so the only way to make a read-then-write
one step there is a real write: the no-op ``SET id=id`` takes SQLite's database
writer lock until the transaction ends. On PostgreSQL the same write locks just
that row. Without it, parallel requests all read the same balance or status and
each one passes its check, which shows up as double charges or double refunds.

These were hand-copied in eleven places; keeping the SQL in one spot means a
typo can't quietly drop the lock in one caller.
"""

from sqlalchemy import text

_LOCK_USER_SQL = text("UPDATE users SET id=id WHERE id=:id")
_LOCK_EXECUTION_SQL = text("UPDATE executions SET id=id WHERE id=:id")


def lock_user_row(db, user_id: int) -> None:
    """Hold the user's row lock (SQLite: the writer lock) until commit or rollback."""
    db.execute(_LOCK_USER_SQL, {"id": user_id})


def lock_execution_row(db, execution_id: int) -> None:
    """Hold the execution's row lock (SQLite: the writer lock) until commit or rollback."""
    db.execute(_LOCK_EXECUTION_SQL, {"id": execution_id})
