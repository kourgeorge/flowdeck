from datetime import datetime
from pathlib import Path
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import Base
from models.db_models import Execution, Report, User
from services.public_stats_service import get_public_stats


def test_public_stats_count_only_completed_ticker_runs():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    try:
        db.add(User(id=1, email="u@example.com", created_at=datetime(2026, 12, 1)))
        db.add_all([
            Execution(id=1, execution_type="ticker", subject_type="ticker",
                      subject_id="AAPL", creator_id=1, status="completed"),
            Execution(id=2, execution_type="ticker", subject_type="ticker",
                      subject_id="AAPL", creator_id=1, status="failed"),
            Execution(id=3, execution_type="ticker", subject_type="ticker",
                      subject_id="MSFT", creator_id=1, status="running"),
            Execution(id=4, execution_type="daily_digest", subject_type="user_date",
                      subject_id="1:2026-12-01", creator_id=1, status="completed"),
        ])
        db.add_all([
            Report(execution_id=1, report_type="market_report", content="a"),
            Report(execution_id=1, report_type="sentiment_report", content="b"),
            Report(execution_id=2, report_type="market_report", content="partial"),
            Report(execution_id=3, report_type="market_report", content="partial"),
            Report(execution_id=4, report_type="daily_digest", content="brief"),
        ])
        db.commit()

        stats = get_public_stats(db)

        assert stats == {
            "total_analyses": 1,
            "total_reports": 2,
            "unique_tickers_analyzed": 1,
        }
    finally:
        db.close()
        engine.dispose()
