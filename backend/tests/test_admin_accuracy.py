import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models.db_models import Execution, Report, User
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


def _quotes(monkeypatch, prices: dict):
    def fake(tickers):
        return {
            t: (None if prices.get(t) is None else {"current_price": prices[t]})
            for t in tickers
        }
    monkeypatch.setattr(admin_service, "_get_current_quotes_for_accuracy", fake)


def _add_run(db, run_id: int, ticker: str, rec: str, price: float, age_hours: float = 1.0) -> None:
    created = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=age_hours)
    db.add(Execution(id=run_id, execution_type="ticker", subject_type="ticker",
                     subject_id=ticker, creator_id=1, status="completed", created_at=created))
    db.add(Report(execution_id=run_id, report_type="final_trade_decision",
                  metadata_json=json.dumps({"recommendation": rec, "current_price": price})))
    db.commit()


def _only_row(db):
    result = admin_service.get_analysis_accuracy(db, 30)
    assert len(result["rows"]) == 1
    return result["summary"], result["rows"][0]


def test_buy_that_went_up_is_correct(db, monkeypatch):
    _add_run(db, 1, "AAPL", "BUY", 100.0)
    _quotes(monkeypatch, {"AAPL": 110.0})
    summary, row = _only_row(db)
    assert row["outcome"] == "correct"
    assert row["is_scored"] is True
    assert row["return_percent"] == 10.0
    assert summary["correct_count"] == 1
    assert summary["accuracy_percent"] == 100.0


def test_sell_that_went_up_is_incorrect(db, monkeypatch):
    _add_run(db, 1, "AAPL", "SELL", 100.0)
    _quotes(monkeypatch, {"AAPL": 110.0})
    summary, row = _only_row(db)
    assert row["outcome"] == "incorrect"
    assert row["is_scored"] is True
    assert summary["incorrect_count"] == 1
    assert summary["accuracy_percent"] == 0.0


def test_flat_price_is_neutral_and_not_scored(db, monkeypatch):
    # A fresh run reads a cached quote equal to its own analysis price.
    _add_run(db, 1, "AAPL", "BUY", 100.0)
    _quotes(monkeypatch, {"AAPL": 100.0})
    summary, row = _only_row(db)
    assert row["outcome"] == "neutral"
    assert row["is_scored"] is False
    assert summary["flat_count"] == 1
    assert summary["scored_rows"] == 0
    assert summary["incorrect_count"] == 0
    assert summary["accuracy_percent"] is None


def test_missing_quote_is_unavailable(db, monkeypatch):
    _add_run(db, 1, "AAPL", "BUY", 100.0)
    _quotes(monkeypatch, {"AAPL": None})
    summary, row = _only_row(db)
    assert row["outcome"] == "unavailable"
    assert row["quote_status"] == "unavailable"
    assert row["is_scored"] is False
    assert summary["unavailable_count"] == 1


def test_only_newest_completed_run_per_ticker_is_listed(db, monkeypatch):
    _add_run(db, 1, "AAPL", "SELL", 100.0, age_hours=48)
    _add_run(db, 2, "AAPL", "BUY", 100.0, age_hours=1)
    _quotes(monkeypatch, {"AAPL": 110.0})
    summary, row = _only_row(db)
    assert row["analysis_run_id"] == 2
    assert row["outcome"] == "correct"
    assert summary["total_rows"] == 1


def test_no_runs_gives_zero_counts(db, monkeypatch):
    _quotes(monkeypatch, {})
    result = admin_service.get_analysis_accuracy(db, 30)
    summary = result["summary"]
    assert result["rows"] == []
    assert summary["accuracy_percent"] is None
    assert all(v == 0 for k, v in summary.items() if k != "accuracy_percent")
    assert summary["flat_count"] == 0
