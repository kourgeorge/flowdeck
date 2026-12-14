"""Public stats: platform-wide counts (analyses, reports, unique tickers)."""

from sqlalchemy import func as sqla_func
from sqlalchemy.orm import Session

from models.db_models import Execution, Report


def get_public_stats(db: Session) -> dict:
    """
    Return total_analyses, total_reports, unique_tickers_analyzed.
    Used by public API (no auth).
    """
    # The logged-out homepage shows these as "AI Analyses Generated" and
    # "Stocks Analyzed". Failed and still-running runs, and daily/weekly
    # briefs (also Executions), are not analyses anyone can read, so count
    # only completed ticker runs, the same rule me_service and admin_service use.
    completed_ticker = (
        Execution.execution_type == "ticker",
        Execution.status == "completed",
    )
    total_analyses = (
        db.query(sqla_func.count(Execution.id))
        .filter(*completed_ticker)
        .scalar() or 0
    )
    total_reports = (
        db.query(sqla_func.count(Report.id))
        .join(Execution, Report.execution_id == Execution.id)
        .filter(*completed_ticker)
        .scalar() or 0
    )
    unique_tickers = (
        db.query(sqla_func.count(sqla_func.distinct(Execution.subject_id)))
        .filter(*completed_ticker)
        .scalar() or 0
    )
    return {
        "total_analyses": int(total_analyses),
        "total_reports": int(total_reports),
        "unique_tickers_analyzed": int(unique_tickers),
    }
