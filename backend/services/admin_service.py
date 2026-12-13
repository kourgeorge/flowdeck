"""Admin read/write: stats, users, reports, analyses, subscriptions, views, mission control data."""

import io
import json
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ai_engine.processing.numbers import to_positive_price
from data_layer import get_data_gateway
from models.db_models import AnalysisJob, Execution, Report, ReportView, Subscription, Usage, User
from services.data_cache import get_cached_batch
from services.cost_facts import cost_unknown, display_cost, known_cost, parse_metadata, number
from services.analysis_outputs import missing_reports


def get_stats(db: Session) -> dict:
    """Platform-wide stats for admin dashboard."""
    now = datetime.now(timezone.utc)
    t24 = now - timedelta(hours=24)
    t7d = now - timedelta(days=7)

    # Use indexed non-nullable columns for COUNT to avoid full table scans.
    # Report.content is a large Text column — counting Report.id forces SQLite
    # to page through every row. Counting an indexed NOT-NULL column uses the
    # index instead.
    total_users = db.query(func.count(User.id)).scalar() or 0
    total_reports = db.query(func.count(Report.execution_id)).scalar() or 0
    total_analysis_runs = db.query(func.count(Execution.status)).scalar() or 0
    total_report_views = db.query(func.count(ReportView.execution_id)).scalar() or 0
    total_subscriptions = db.query(func.count(Subscription.user_id)).scalar() or 0
    analyses_last_24h = (
        db.query(func.count(Execution.status)).filter(Execution.created_at >= t24).scalar() or 0
    )
    analyses_last_7d = (
        db.query(func.count(Execution.status)).filter(Execution.created_at >= t7d).scalar() or 0
    )
    reports_last_24h = (
        db.query(func.count(Report.execution_id)).filter(Report.created_at >= t24).scalar() or 0
    )
    reports_last_7d = (
        db.query(func.count(Report.execution_id)).filter(Report.created_at >= t7d).scalar() or 0
    )

    return {
        "total_users": total_users,
        "total_reports": total_reports,
        "total_analysis_runs": total_analysis_runs,
        "total_report_views": total_report_views,
        "total_subscriptions": total_subscriptions,
        "analyses_last_24h": analyses_last_24h,
        "analyses_last_7d": analyses_last_7d,
        "reports_last_24h": reports_last_24h,
        "reports_last_7d": reports_last_7d,
    }


def list_users(
    db: Session, limit: int, offset: int, search: str = ""
) -> tuple[list[dict], int]:
    """List users with ledger balances and subscription counts. Returns (items, total)."""
    query = db.query(User)
    if search.strip():
        query = query.filter(or_(User.email.contains(search.strip(), autoescape=True),
                                 User.name.contains(search.strip(), autoescape=True)))
    total = query.count()
    rows = (
        query.order_by(User.created_at.desc(), User.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    user_ids = [u.id for u in rows]
    if not user_ids:
        return [], total

    balances = (
        db.query(Usage.user_id, func.sum(Usage.amount))
        .filter(Usage.user_id.in_(user_ids))
        .group_by(Usage.user_id)
    )
    balance_by_user = {uid: int(balance) for uid, balance in balances}
    sub_counts = (
        db.query(Subscription.user_id, func.count(Subscription.id))
        .filter(Subscription.user_id.in_(user_ids))
        .group_by(Subscription.user_id)
    )
    count_by_user = {uid: c for uid, c in sub_counts}

    items = [
        {
            "id": u.id,
            "email": u.email,
            "name": u.name,
            # The legacy column is only an opening balance for users whose
            # ledger has not been initialized yet (e.g. immediately after signup).
            "token_balance": balance_by_user.get(u.id, u.token_balance),
            "created_at": u.created_at,
            "subscription_count": count_by_user.get(u.id, 0),
            "is_admin": u.is_admin,
        }
        for u in rows
    ]
    return items, total


def list_reports(db: Session, limit: int) -> tuple[list[dict], int]:
    """Latest reports with execution id and subject_id. Returns (items, total)."""
    # Count via the indexed execution_id (NOT NULL) — avoids a full table scan
    # through the large content TEXT pages that COUNT(id) would trigger in SQLite.
    total = db.query(func.count(Report.execution_id)).scalar() or 0
    # Select only the columns needed — deliberately excludes Report.content (large Text column)
    rows_with_run = (
        db.query(
            Report.id,
            Report.execution_id,
            Report.report_type,
            Report.metadata_json,
            Report.created_at,
            Execution.id.label("ex_id"),
            Execution.subject_id,
        )
        .outerjoin(Execution, Report.execution_id == Execution.id)
        .order_by(Report.created_at.desc())
        .limit(limit)
        .all()
    )
    items = []
    for r_id, _ex_fk, report_type, metadata_json, created_at, ex_id, subject_id in rows_with_run:
        meta = parse_metadata(metadata_json)
        items.append({
            "id": r_id,
            "ticker": subject_id or "",
            "analysis_run_id": ex_id or 0,
            "report_type": report_type,
            "created_at": created_at,
            "input_tokens": int(number(meta.get("input_tokens"))),
            "output_tokens": int(number(meta.get("output_tokens"))),
            "total_tokens": int(number(meta.get("total_tokens"))),
            "cost_usd": display_cost(meta),
            "known_cost_usd": known_cost(meta),
            "cost_unknown": cost_unknown(meta),
        })
    return items, total


def get_report_detail(db: Session, report_id: int) -> Optional[dict[str, Any]]:
    """Return one report with raw content and metadata for admin inspection."""
    row = (
        db.query(Report, Execution.id, Execution.subject_id)
        .outerjoin(Execution, Report.execution_id == Execution.id)
        .filter(Report.id == report_id)
        .first()
    )
    if not row:
        return None

    report, ex_id, subject_id = row
    metadata = None
    if report.metadata_json:
        try:
            metadata = json.loads(report.metadata_json) or {}
        except Exception:
            metadata = None

    meta_for_costs = metadata if isinstance(metadata, dict) else {}
    return {
        "id": report.id,
        "ticker": subject_id or "",
        "analysis_run_id": ex_id or 0,
        "report_type": report.report_type,
        "created_at": report.created_at,
        "content": report.content,
        "metadata": metadata if isinstance(metadata, dict) else None,
        "metadata_raw": report.metadata_json,
        "input_tokens": int(number(meta_for_costs.get("input_tokens"))),
        "output_tokens": int(number(meta_for_costs.get("output_tokens"))),
        "total_tokens": int(number(meta_for_costs.get("total_tokens"))),
        "cost_usd": display_cost(meta_for_costs),
        "known_cost_usd": known_cost(meta_for_costs),
        "cost_unknown": cost_unknown(meta_for_costs),
    }


def build_analysis_reports_zip(
    db: Session,
    analysis_run_id: int,
) -> Optional[tuple[bytes, str]]:
    """Return an in-memory zip of all reports for one analysis run."""
    execution = db.query(Execution).filter(Execution.id == analysis_run_id).first()
    if not execution:
        return None

    reports = (
        db.query(Report)
        .filter(Report.execution_id == analysis_run_id)
        .order_by(Report.created_at.asc(), Report.report_type.asc())
        .all()
    )
    if not reports:
        return None

    ticker = (execution.subject_id or "analysis").upper()
    filename = f"{ticker}_analysis_{analysis_run_id}_reports.zip"

    zip_buffer = io.BytesIO()

    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        manifest = {
            "analysis_run_id": analysis_run_id,
            "ticker": ticker,
            "status": execution.status,
            "created_at": execution.created_at.isoformat() if execution.created_at else None,
            "completed_at": (
                execution.completed_at.isoformat()
                if getattr(execution, "completed_at", None)
                else None
            ),
            "report_count": len(reports),
            "reports": [],
        }

        for report in reports:
            safe_report_type = "".join(
                ch if ch.isalnum() or ch in ("-", "_") else "_"
                for ch in (report.report_type or "report")
            )
            arcname = f"reports/{safe_report_type}.md"

            content = report.content or ""
            zf.writestr(arcname, content)

            metadata: dict[str, Any] | None = None
            if report.metadata_json:
                try:
                    metadata = json.loads(report.metadata_json)
                except Exception:
                    metadata = None
            if metadata is not None:
                zf.writestr(
                    f"reports/{safe_report_type}.metadata.json",
                    json.dumps(metadata, indent=2, sort_keys=True),
                )

            manifest["reports"].append(
                {
                    "id": report.id,
                    "report_type": report.report_type,
                    "created_at": report.created_at.isoformat() if report.created_at else None,
                    "has_metadata": metadata is not None,
                    "content_source": "database",
                }
            )

        zf.writestr(
            "analysis.json",
            json.dumps(manifest, indent=2, sort_keys=True),
        )

    return zip_buffer.getvalue(), filename


def list_analyses(db: Session, limit: int, offset: int, ticker: str = "", creator: str = "") -> tuple[list[dict], int]:
    """Recent analysis runs with creator email and token/cost sums. Returns (items, total)."""
    query = db.query(Execution, User.email).join(User, User.id == Execution.creator_id)
    if ticker.strip():
        query = query.filter(Execution.subject_id.contains(ticker.strip().upper(), autoescape=True))
    if creator.strip():
        query = query.filter(User.email.contains(creator.strip(), autoescape=True))
    total = query.count()
    rows = (
        query.order_by(Execution.created_at.desc(), Execution.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    ex_ids = [ex.id for ex, _ in rows]
    sums_by_ex: dict[int, tuple[int, int, float]] = {}
    # A run with even one unpriced report has no honest total; show it as unknown
    # rather than a smaller sum that looks like the full price.
    unknown_cost_ex: set[int] = set()
    if ex_ids:
        reports = (
            db.query(Report.execution_id, Report.metadata_json)
            .filter(Report.execution_id.in_(ex_ids))
            .all()
        )
        for ex_id, meta_json in reports:
            if ex_id is None:
                continue
            meta = parse_metadata(meta_json)
            inp = meta.get("input_tokens")
            out = meta.get("output_tokens")
            if cost_unknown(meta):
                unknown_cost_ex.add(ex_id)
            cost = known_cost(meta)
            prev_inp, prev_out, prev_cost = sums_by_ex.get(ex_id, (0, 0, 0.0))
            sums_by_ex[ex_id] = (
                prev_inp + (int(number(inp))),
                prev_out + (int(number(out))),
                prev_cost + cost,
            )

    items = []
    for ex, email in rows:
        inp, out, cost = sums_by_ex.get(ex.id, (0, 0, 0.0))
        tot = inp + out
        items.append({
            "id": ex.id,
            "ticker": ex.subject_id if ex.execution_type == "ticker" else (ex.subject_id or ""),
            "creator_id": ex.creator_id,
            "creator_email": email or "",
            "earned_tokens": ex.earned_tokens,
            "created_at": ex.created_at,
            "status": ex.status,
            "error_message": ex.error_message,
            "input_tokens": inp if inp else None,
            "output_tokens": out if out else None,
            "total_tokens": tot if tot else None,
            "cost_usd": None if ex.id in unknown_cost_ex else (round(cost, 6) if cost else None),
            "known_cost_usd": round(cost, 6),
            "cost_unknown": ex.id in unknown_cost_ex,
        })
    return items, total


def list_subscriptions(
    db: Session, limit: int, offset: int
) -> tuple[list[dict], int]:
    """List subscriptions with user email. Returns (items, total)."""
    total = db.query(func.count(Subscription.id)).scalar() or 0
    rows = (
        db.query(Subscription, User.email)
        .join(User, User.id == Subscription.user_id)
        .order_by(Subscription.created_at.desc(), Subscription.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    items = [
        {
            "id": s.id,
            "user_id": s.user_id,
            "user_email": email or "",
            "ticker": s.ticker,
            "email_updates": getattr(s, "email_updates", True),
            "created_at": s.created_at,
        }
        for s, email in rows
    ]
    return items, total


def get_views_for_run(
    db: Session, analysis_run_id: int, limit: int, offset: int
) -> tuple[list[dict], int]:
    """Individual views for one analysis run. Returns (items, total)."""
    ex = db.query(Execution).filter(Execution.id == analysis_run_id).first()
    if not ex:
        return [], 0
    ticker_upper = (ex.subject_id or "").upper() if ex.execution_type == "ticker" else (ex.subject_id or "")
    base_query = (
        db.query(ReportView, User.email, User.name)
        .outerjoin(User, User.id == ReportView.viewer_id)
        .filter(ReportView.execution_id == ex.id)
    )
    total = base_query.count() or 0
    rows = (
        base_query
        .order_by(ReportView.viewed_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    items = [
        {
            "id": view.id,
            "ticker": ticker_upper,
            "analysis_run_id": ex.id,
            "viewer_id": view.viewer_id,
            "viewer_email": email or f"[deleted user id={view.viewer_id}]",
            "viewer_name": name,
            "viewed_at": view.viewed_at,
        }
        for view, email, name in rows
    ]
    return items, total


def get_views(db: Session, limit: int, offset: int) -> tuple[list[dict], int]:
    """All report views with viewer identity. Returns (items, total)."""
    total = db.query(func.count(ReportView.id)).scalar() or 0
    rows = (
        db.query(ReportView, Execution.subject_id, Execution.id, User.email, User.name)
        .outerjoin(Execution, ReportView.execution_id == Execution.id)
        .outerjoin(User, User.id == ReportView.viewer_id)
        .order_by(ReportView.viewed_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    items = [
        {
            "id": view.id,
            "ticker": (ticker or "").upper(),
            "analysis_run_id": ex_id or 0,
            "viewer_id": view.viewer_id,
            "viewer_email": email or f"[deleted user id={view.viewer_id}]",
            "viewer_name": name,
            "viewed_at": view.viewed_at,
        }
        for view, ticker, ex_id, email, name in rows
    ]
    return items, total


def get_view_runs(db: Session, limit: int, offset: int = 0) -> tuple[list[dict], int]:
    """Runs with unique view counts. Returns (runs, total_runs_with_views)."""
    rows = (
        db.query(
            Execution.subject_id,
            Execution.id,
            func.count(ReportView.id).label("unique_views"),
            func.max(ReportView.viewed_at).label("last_viewed_at"),
        )
        .join(ReportView, ReportView.execution_id == Execution.id)
        .group_by(Execution.id, Execution.subject_id)
        .order_by(
            Execution.id.desc(),
            Execution.subject_id.asc(),
            func.max(ReportView.viewed_at).desc(),
            func.count(ReportView.id).desc(),
        )
        .offset(offset)
        .limit(limit)
        .all()
    )
    total_runs_with_views = (
        db.query(func.count(func.distinct(ReportView.execution_id)))
        .filter(ReportView.execution_id.isnot(None))
        .scalar()
        or 0
    )
    runs = [
        {
            "ticker": (ticker or "").upper(),
            "analysis_run_id": ex_id,
            "unique_views": int(unique_views or 0),
            "last_viewed_at": last_viewed_at,
        }
        for ticker, ex_id, unique_views, last_viewed_at in rows
        if last_viewed_at is not None
    ]
    return runs, total_runs_with_views


def get_views_daily(db: Session, days: int) -> list[dict]:
    """Count of report views per day for the last N days. Returns list of {date, count}."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        db.query(
            func.date(ReportView.viewed_at).label("day"),
            func.count(ReportView.id).label("count"),
        )
        .filter(ReportView.viewed_at >= since)
        .group_by("day")
        .order_by("day")
        .all()
    )
    today = date.today()
    start = (datetime.now(timezone.utc) - timedelta(days=days - 1)).date()
    count_by_day = {r.day: r.count for r in rows}  # type: ignore
    result = []
    current = start
    while current <= today:
        date_str = str(current)
        count_val = count_by_day.get(date_str, 0)  # type: ignore[arg-type]
        result.append({"date": date_str, "count": count_val})
        current += timedelta(days=1)
    return result


def get_analyses_daily(db: Session, days: int) -> list[dict]:
    """Count of analysis runs per day for the last N days. Returns list of {date, count}."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        db.query(
            func.date(Execution.created_at).label("day"),
            func.count(Execution.id).label("count"),
        )
        .filter(Execution.created_at >= since)
        .group_by("day")
        .order_by("day")
        .all()
    )
    today = date.today()
    start = (datetime.now(timezone.utc) - timedelta(days=days - 1)).date()
    count_by_day = {r.day: r.count for r in rows}  # type: ignore
    result = []
    current = start
    while current <= today:
        date_str = str(current)
        count_val = count_by_day.get(date_str, 0)  # type: ignore[arg-type]
        result.append({"date": date_str, "count": count_val})
        current += timedelta(days=1)
    return result


def _parse_report_metadata(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _normalize_recommendation(value: Any) -> Optional[str]:
    rec = str(value or "").strip().upper()
    if not rec:
        return None
    aliases = {
        "STRONG_BUY": "BUY",
        "OUTPERFORM": "BUY",
        "OVERWEIGHT": "BUY",
        "ACCUMULATE": "BUY",
        "BUY": "BUY",
        "STRONG_SELL": "SELL",
        "UNDERPERFORM": "SELL",
        "UNDERWEIGHT": "SELL",
        "REDUCE": "SELL",
        "SELL": "SELL",
        "HOLD": "HOLD",
        "NEUTRAL": "HOLD",
        "MARKET_PERFORM": "HOLD",
    }
    return aliases.get(rec, rec if rec in {"BUY", "SELL", "HOLD"} else None)


def _coerce_price(value: Any) -> Optional[float]:
    price = to_positive_price(value)
    return None if price is None else round(price, 4)


def _extract_accuracy_inputs(report_rows: list[tuple[str, Optional[str]]]) -> tuple[Optional[str], Optional[float]]:
    rows = {kind: _parse_report_metadata(raw) for kind, raw in report_rows}
    for kind in ("trader_investment_plan", "final_trade_decision", "investment_plan"):
        meta = rows.get(kind)
        if not meta:
            continue
        rec = _normalize_recommendation(meta.get("recommendation") or meta.get("trader_recommendation"))
        price = _coerce_price(meta.get("current_price") or meta.get("analysis_price") or meta.get("price"))
        # Once a final report exists, missing data is unavailable, not a reason
        # to score an earlier and potentially contradictory recommendation.
        return rec, price
    return None, None


def _get_current_quotes_for_accuracy(tickers: list[str]) -> dict[str, Optional[dict[str, Any]]]:
    unique_tickers = []
    seen: set[str] = set()
    for ticker in tickers:
        ticker_upper = str(ticker or "").strip().upper()
        if not ticker_upper or ticker_upper in seen:
            continue
        seen.add(ticker_upper)
        unique_tickers.append(ticker_upper)

    if not unique_tickers:
        return {}

    ttl_seconds = 60.0
    key_pairs = [(f"admin_accuracy_quote:{ticker}", ttl_seconds) for ticker in unique_tickers]

    def _fetch_batch(keys: list[str]) -> dict[str, Optional[dict[str, Any]]]:
        key_to_ticker = {key: key.split("admin_accuracy_quote:", 1)[-1] for key in keys}
        fetched = get_data_gateway().get_quotes_batch(list(key_to_ticker.values()))
        return {key: fetched.get(ticker) for key, ticker in key_to_ticker.items()}

    cached = get_cached_batch(key_pairs, _fetch_batch)
    return {
        ticker: cached.get(f"admin_accuracy_quote:{ticker}")
        for ticker in unique_tickers
    }


def get_analysis_accuracy(db: Session, days: int) -> dict[str, Any]:
    """Return per-analysis recommendation accuracy rows and summary for completed ticker analyses."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    latest_per_ticker = (
        db.query(
            Execution.subject_id.label("subject_id"),
            func.max(Execution.id).label("latest_execution_id"),
        )
        .filter(
            Execution.execution_type == "ticker",
            Execution.status == "completed",
            Execution.created_at >= since,
        )
        .group_by(Execution.subject_id)
        .subquery()
    )

    execution_rows = (
        db.query(Execution.id, Execution.subject_id, Execution.created_at)
        .join(
            latest_per_ticker,
            Execution.id == latest_per_ticker.c.latest_execution_id,
        )
        .order_by(Execution.created_at.desc(), Execution.id.desc())
        .all()
    )

    if not execution_rows:
        return {
            "period_days": days,
            "summary": {
                "total_rows": 0,
                "scored_rows": 0,
                "correct_count": 0,
                "incorrect_count": 0,
                "hold_count": 0,
                "unavailable_count": 0,
                "buy_count": 0,
                "sell_count": 0,
                "accuracy_percent": None,
            },
            "rows": [],
        }

    execution_ids = [int(execution_id) for execution_id, _subject_id, _created_at in execution_rows]
    report_rows = (
        db.query(Report.execution_id, Report.report_type, Report.metadata_json)
        .filter(Report.execution_id.in_(execution_ids))
        .all()
    )
    reports_by_execution: dict[int, list[tuple[str, Optional[str]]]] = {}
    for execution_id, report_type, metadata_json in report_rows:
        reports_by_execution.setdefault(int(execution_id), []).append(
            (str(report_type or ""), str(metadata_json) if metadata_json is not None else None)
        )

    ticker_list = [
        str(subject_id).upper()
        for _execution_id, subject_id, _created_at in execution_rows
        if subject_id is not None
    ]
    current_quotes = _get_current_quotes_for_accuracy(ticker_list)

    rows: list[dict[str, Any]] = []
    correct_count = 0
    incorrect_count = 0
    hold_count = 0
    unavailable_count = 0
    buy_count = 0
    sell_count = 0

    for execution_id, subject_id, created_at in execution_rows:
        run_id = int(execution_id)
        ticker = str(subject_id or "").upper()
        recommendation, analysis_price = _extract_accuracy_inputs(reports_by_execution.get(run_id, []))
        quote = current_quotes.get(ticker) or {}
        current_price = _coerce_price(quote.get("current_price"))
        return_percent: Optional[float] = None
        if analysis_price is not None and current_price is not None and analysis_price > 0:
            return_percent = round(((current_price - analysis_price) / analysis_price) * 100.0, 2)

        outcome = "unavailable"
        is_scored = False
        if recommendation == "HOLD":
            outcome = "neutral"
            hold_count += 1
        elif recommendation == "BUY":
            buy_count += 1
            if analysis_price is not None and current_price is not None:
                is_scored = True
                if current_price > analysis_price:
                    outcome = "correct"
                    correct_count += 1
                else:
                    outcome = "incorrect"
                    incorrect_count += 1
            else:
                unavailable_count += 1
        elif recommendation == "SELL":
            sell_count += 1
            if analysis_price is not None and current_price is not None:
                is_scored = True
                if current_price < analysis_price:
                    outcome = "correct"
                    correct_count += 1
                else:
                    outcome = "incorrect"
                    incorrect_count += 1
            else:
                unavailable_count += 1
        else:
            unavailable_count += 1

        rows.append({
            "analysis_run_id": run_id,
            "ticker": ticker,
            "created_at": created_at,
            "recommendation": recommendation,
            "analysis_price": analysis_price,
            "current_price": current_price,
            "return_percent": return_percent,
            "outcome": outcome,
            "is_scored": is_scored,
            "quote_status": "available" if current_price is not None else "unavailable",
        })

    scored_rows = correct_count + incorrect_count
    accuracy_percent = round((correct_count / scored_rows) * 100.0, 2) if scored_rows > 0 else None
    return {
        "period_days": days,
        "summary": {
            "total_rows": len(rows),
            "scored_rows": scored_rows,
            "correct_count": correct_count,
            "incorrect_count": incorrect_count,
            "hold_count": hold_count,
            "unavailable_count": unavailable_count,
            "buy_count": buy_count,
            "sell_count": sell_count,
            "accuracy_percent": accuracy_percent,
        },
        "rows": rows,
    }


# --- Mission control (file + cache + DB) ---

_MAJOR_STOCKS_SECTORS_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "major_stocks_sectors.json"
)


def load_mission_control_entries(path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Load mission control ticker entries from JSON file."""
    from json import load as json_load
    p = path or _MAJOR_STOCKS_SECTORS_PATH
    if not p.exists():
        return []
    try:
        with p.open("r", encoding="utf-8") as f:
            data = json_load(f)
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key, item in data.items():
        ticker_raw = key
        name = None
        sector = None
        industry = None
        quote_type = None
        market_cap = None

        if isinstance(item, dict):
            ticker_raw = item.get("ticker") or key
            name_raw = item.get("name")
            sector_raw = item.get("sector")
            industry_raw = item.get("industry")
            quote_type_raw = item.get("quote_type")
            market_cap_raw = item.get("market_cap")
            name = str(name_raw).strip() if name_raw is not None else None
            sector = str(sector_raw).strip() if sector_raw is not None else None
            industry = str(industry_raw).strip() if industry_raw is not None else None
            quote_type = (
                str(quote_type_raw).strip().upper() if quote_type_raw is not None else None
            )
            if market_cap_raw is not None:
                try:
                    market_cap = float(market_cap_raw)
                except (TypeError, ValueError):
                    market_cap = None

        ticker = str(ticker_raw or "").strip().upper()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        entries.append({
            "ticker": ticker,
            "name": name,
            "sector": sector,
            "industry": industry,
            "quote_type": quote_type,
            "market_cap": market_cap,
        })

    def _quote_type_sort_rank(qt: Optional[str]) -> int:
        return 0 if str(qt or "").strip().upper() == "EQUITY" else 1

    entries.sort(key=lambda item: (_quote_type_sort_rank(item.get("quote_type")), item["ticker"] or ""))
    return entries


def list_active_analyses(db: Session) -> list[dict]:
    from services.data_cache import list_running_analyses, get_stop_requested
    cached = {row["analysis_run_id"]: row for row in list_running_analyses("ticker")}
    rows = db.query(Execution, AnalysisJob).outerjoin(AnalysisJob, AnalysisJob.execution_id == Execution.id).filter(
        Execution.execution_type == "ticker", Execution.status.in_(("queued", "running"))).all()
    result = []
    for ex, job in rows:
        progress = cached.get(ex.id, {})
        parameters = parse_metadata(job.parameters_json) if job else {}
        result.append({**progress, "analysis_run_id": ex.id, "ticker": ex.subject_id,
            "date": parameters.get("analysis_date") or progress.get("date") or ex.created_at.date().isoformat(),
            "status": "stopping" if get_stop_requested(ex.id) else ex.status,
            "created_at": ex.created_at.replace(tzinfo=timezone.utc).isoformat()})
    return result


def get_running_statuses_by_ticker(tickers: list[str], db: Session) -> dict[str, dict]:
    allowed = {ticker.upper() for ticker in tickers}
    return {row["ticker"].upper(): row for row in list_active_analyses(db) if row["ticker"].upper() in allowed}


def get_tickers_with_report_on_date(db: Session, date_str: str) -> set[str]:
    rows = db.query(Execution, AnalysisJob).outerjoin(AnalysisJob, AnalysisJob.execution_id == Execution.id).filter(
        Execution.execution_type == "ticker", Execution.status == "completed",
        func.date(Execution.created_at) == date_str).all()
    if not rows:
        return set()
    reports = {}
    for report in db.query(Report).filter(Report.execution_id.in_([ex.id for ex, _ in rows])):
        reports.setdefault(report.execution_id, []).append(report)
    return {ex.subject_id.upper() for ex, job in rows if not missing_reports(
        reports.get(ex.id, []), parse_metadata(job.parameters_json).get("analysts", []) if job else [], legacy=job is None)}


def get_mission_control_items(db: Session) -> list[dict]:
    """
    Build mission control list: entries from file + last_completed from DB + running from cache.
    Returns list of dicts suitable for MissionControlTickerItem.
    """
    from services.data_cache import list_running_analyses

    mission_entries = load_mission_control_entries()
    mission_tickers = [str(item.get("ticker") or "").upper() for item in mission_entries if item.get("ticker")]
    ticker_set = set(mission_tickers)

    by_ticker = get_running_statuses_by_ticker(mission_tickers, db)

    # Last completed per ticker from DB with report counts and status
    last_completed = {}
    report_counts = {}
    execution_statuses = {}
    
    # Get the latest execution per ticker (completed or failed) using status and completed_at fields
    # We need to get the most recent execution for each ticker
    from sqlalchemy import and_
    
    # Subquery to get the latest execution ID per ticker
    latest_exec_subq = (
        db.query(
            Execution.subject_id,
            func.max(Execution.id).label("latest_id")
        )
        .filter(
            Execution.execution_type == "ticker",
            Execution.status.in_(["completed", "failed"])
        )
        .group_by(Execution.subject_id)
        .subquery()
    )
    
    # Get details of the latest executions
    for subject_id, completed_at, report_count, status in db.query(
        Execution.subject_id,
        Execution.completed_at,
        func.count(Report.id),
        Execution.status
    ).join(
        latest_exec_subq,
        and_(
            Execution.subject_id == latest_exec_subq.c.subject_id,
            Execution.id == latest_exec_subq.c.latest_id
        )
    ).join(
        Report, Report.execution_id == Execution.id, isouter=True
    ).group_by(
        Execution.subject_id, Execution.completed_at, Execution.status
    ).all():
        ticker_upper = str(subject_id).upper()
        if ticker_upper in ticker_set:
            report_counts[ticker_upper] = report_count
            execution_statuses[ticker_upper] = status

    for ticker, completed_at in db.query(Execution.subject_id, func.max(Execution.completed_at)).filter(
        Execution.execution_type == "ticker", Execution.status == "completed").group_by(Execution.subject_id):
        if ticker.upper() in ticker_set:
            last_completed[ticker.upper()] = completed_at

    # Get subscription counts per ticker
    subscription_counts = {}
    for ticker, count in db.query(
        Subscription.ticker,
        func.count(Subscription.id)
    ).filter(
        Subscription.ticker.in_(mission_tickers)
    ).group_by(
        Subscription.ticker
    ).all():
        ticker_upper = str(ticker).upper()
        subscription_counts[ticker_upper] = count

    def _calculate_priority(
        market_cap: Optional[float],
        subscription_count: int,
        last_completed_at: Optional[datetime],
        last_status: Optional[str]
    ) -> float:
        """
        Calculate priority score for rerunning analysis (0-100 scale).
        Higher score = higher priority.
        Only considers stocks that have been executed at least once.
        
        Formula: priority = (days_since_last_run × market_cap_factor × subscription_factor) / normalization
        
        Factors:
        1. Failed status: Always returns 100 (highest priority)
        2. Days since last run (0-30+ days) - PRIMARY factor
        3. Market cap factor (1.0-1.5x multiplier) - modest boost for larger companies
        4. Subscription factor (1.0-2.0x multiplier) - boost for subscribed stocks
        
        Score normalized to 0-100 range.
        Returns 0 for never-executed stocks.
        """
        # Never executed = 0 priority (excluded from consideration)
        if last_status is None:
            return 0.0
        
        # Failed executions get maximum priority
        if last_status == "failed":
            return 100.0
        
        # Calculate days since last run (PRIMARY factor)
        if last_completed_at:
            now = datetime.now(timezone.utc)
            # Ensure last_completed_at is timezone-aware
            if last_completed_at.tzinfo is None:
                last_completed_at = last_completed_at.replace(tzinfo=timezone.utc)
            days_since = (now - last_completed_at).total_seconds() / 86400
        else:
            # Has status but no completed_at (shouldn't happen, but handle gracefully)
            days_since = 15.0  # Assume moderate age
        
        # Normalize days to 0-50 range (50 = 30+ days old)
        # This makes days the dominant factor
        days_score = min(50.0, (days_since / 30.0) * 50.0)
        
        # Market cap factor (1.0 to 1.5x multiplier)
        # Modest boost for larger companies
        market_cap_factor = 1.0
        if market_cap and market_cap > 0:
            import math
            # Log scale: $1B = 1.0x, $100B = 1.25x, $1T+ = 1.5x
            market_cap_billions = market_cap / 1_000_000_000
            if market_cap_billions > 0:
                log_cap = math.log10(market_cap_billions)
                # Scale: 0 (1B) to 3 (1T) -> 1.0 to 1.5
                market_cap_factor = 1.0 + min(0.5, max(0.0, log_cap / 6.0))
        
        # Subscription factor (1.0 to 2.0x multiplier)
        # More subscriptions = higher priority
        # 0 subs = 1.0x, 1 sub = 1.2x, 3 subs = 1.6x, 5+ subs = 2.0x
        subscription_factor = 1.0 + min(1.0, subscription_count * 0.2)
        
        # Calculate raw score: days × market_cap_factor × subscription_factor
        raw_score = days_score * market_cap_factor * subscription_factor
        
        # Normalize to 0-100 range
        # Max possible: 50 × 1.5 × 2.0 = 150, so divide by 1.5 to get 0-100
        normalized_score = min(100.0, raw_score / 1.5)
        
        return round(normalized_score, 2)

    def _quote_type_sort_rank(qt: Optional[str]) -> int:
        return 0 if str(qt or "").strip().upper() == "EQUITY" else 1

    def _entry_sort_key(entry: dict) -> tuple:
        ticker_upper = str(entry.get("ticker") or "").upper()
        completed_at = last_completed.get(ticker_upper)
        completed_ts = completed_at.timestamp() if completed_at is not None else 0.0
        return (
            _quote_type_sort_rank(entry.get("quote_type")),
            0 if completed_at is not None else 1,
            -completed_ts,
            ticker_upper,
        )

    items = []
    for entry in sorted(mission_entries, key=_entry_sort_key):
        ticker_upper = str(entry.get("ticker") or "").upper()
        if not ticker_upper:
            continue
        running = by_ticker.get(ticker_upper)
        sub_count = subscription_counts.get(ticker_upper, 0)
        last_completed_at = last_completed.get(ticker_upper)
        last_status = execution_statuses.get(ticker_upper)
        priority = _calculate_priority(
            entry.get("market_cap"),
            sub_count,
            last_completed_at,
            last_status
        )
        items.append({
            "ticker": ticker_upper,
            "name": entry.get("name"),
            "quote_type": entry.get("quote_type"),
            "market_cap": entry.get("market_cap"),
            "last_completed_at": last_completed_at,
            "report_count": report_counts.get(ticker_upper),
            "sector": entry.get("sector"),
            "industry": entry.get("industry"),
            "is_running": running is not None,
            "running_analysis_id": running.get("analysis_run_id") if running else None,
            "subscription_count": sub_count,
            "priority_score": priority,
            "last_status": execution_statuses.get(ticker_upper),
        })
    return items


def _json_or_none(raw: Optional[str]) -> Any:
    # The job writes these with json.dumps, but a half-written or hand-edited row
    # must not take the whole admin list down.
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def list_watchlist_updates(
    db: Session,
    *,
    local_date: Optional[str] = None,
    user: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """Morning watchlist update rows (newest first) with the user's email. Read-only."""
    from models.db_models import WatchlistUpdate

    q = db.query(WatchlistUpdate, User.email).join(User, User.id == WatchlistUpdate.user_id)
    if local_date:
        q = q.filter(WatchlistUpdate.local_date == local_date)
    if status:
        q = q.filter(WatchlistUpdate.status == status)
    if user:
        # isdigit() is true for "²" / "①" (int() fails on them), and very long
        # digit strings overflow the Postgres integer column; only short ASCII
        # digits count as a user id.
        if user.isascii() and user.isdigit() and len(user) < 10:
            q = q.filter(WatchlistUpdate.user_id == int(user))
        else:
            escaped = user.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            q = q.filter(User.email.ilike(f"%{escaped}%", escape="\\"))
    total = q.count()
    rows = (
        q.order_by(WatchlistUpdate.local_date.desc(), WatchlistUpdate.id.desc())
        .offset(offset).limit(limit).all()
    )
    return [
        {
            "id": row.id,
            "user_id": row.user_id,
            "email": email,
            "local_date": row.local_date,
            "status": row.status,
            "attempts": row.attempts,
            "moves": _json_or_none(row.moves_json) or [],
            "article": _json_or_none(row.article_json),
            "error_message": row.error_message,
            "sent_at": row.sent_at,
            "created_at": row.created_at,
        }
        for row, email in rows
    ], total
