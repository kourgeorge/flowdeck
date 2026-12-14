from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models.db_models import Execution, ReportView, User
from services import admin_service


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add(User(id=1, email="a@example.com"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _pin_clock(monkeypatch, when: datetime) -> None:
    monkeypatch.setattr(admin_service, "_utcnow", lambda: when)


def _add_run(db, run_id: int, created_at: datetime) -> None:
    db.add(Execution(id=run_id, execution_type="ticker", subject_type="ticker",
                     subject_id="AAPL", creator_id=1, created_at=created_at))


def test_analyses_daily_counts_and_zero_fill(db, monkeypatch):
    _pin_clock(monkeypatch, datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc))
    _add_run(db, 1, datetime(2026, 12, 14, 1, 0))
    _add_run(db, 2, datetime(2026, 12, 14, 11, 0))
    _add_run(db, 3, datetime(2026, 12, 12, 0, 5))
    _add_run(db, 4, datetime(2026, 12, 7, 23, 0))  # outside a 7-day window
    db.commit()

    result = admin_service.get_analyses_daily(db, 7)

    assert [r["date"] for r in result] == [f"2026-12-{d:02d}" for d in range(8, 15)]
    counts = {r["date"]: r["count"] for r in result}
    assert counts["2026-12-14"] == 2
    assert counts["2026-12-12"] == 1
    assert sum(counts.values()) == 3


def test_views_daily_last_day_is_utc_today_just_after_utc_midnight(db, monkeypatch):
    # Just after UTC midnight: a server west of UTC still has a local date of
    # yesterday, and one east of UTC is already ahead. Neither may shift the range.
    _pin_clock(monkeypatch, datetime(2026, 12, 14, 0, 1, tzinfo=timezone.utc))
    _add_run(db, 1, datetime(2026, 12, 13, 10, 0))
    _add_run(db, 2, datetime(2026, 12, 13, 11, 0))
    # One view per (run, viewer) is enforced, hence two runs.
    db.add(ReportView(execution_id=1, viewer_id=1, viewed_at=datetime(2026, 12, 14, 0, 0, 30)))
    db.add(ReportView(execution_id=2, viewer_id=1, viewed_at=datetime(2026, 12, 13, 23, 59)))
    db.commit()

    result = admin_service.get_views_daily(db, 3)

    assert len(result) == 3
    assert result[-1] == {"date": "2026-12-14", "count": 1}
    assert result[-2] == {"date": "2026-12-13", "count": 1}
    assert result[0] == {"date": "2026-12-12", "count": 0}
