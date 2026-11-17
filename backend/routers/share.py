"""
Public share endpoint: resolve token to report data (no auth).

Token encodes execution_id only. Report type is determined from Execution.execution_type.
Resolvers are registered per execution_type; add a new resolver to support a new report kind.
"""

import json
from typing import Any, Callable, Dict, List

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from ai_engine.tradingagents.agents.utils.trace_utils import sort_agent_steps
from database import SessionLocal
from data_layer import get_data_gateway
from models.db_models import Execution, Report
from services.share_service import decode_share_token

router = APIRouter(prefix="/api/share", tags=["Share Links"])

# This route needs no login, so an agent step may only carry fields that are
# safe for anyone holding the link. Allowlist, not blocklist: a new step field
# stays private until someone decides it is public.
#   - message_preview is the full prompt. Daily-brief prompts embed
#     user_context_snapshot (owner's email, name, date of birth, goals, token
#     balance, admin flag, saved AI memory).
#   - extra holds raw provider errors (str(e)) that can include internal
#     LiteLLM URLs.
#   - observation_preview / tool_args / tool_calls echo tool inputs and
#     outputs, which can carry the same prompt-derived data or raw errors.
#   - usage is cost data; the share page never shows it (canViewCost=false).
# We keep the step list itself so the shared page still shows the timeline
# of which agents ran and what they concluded.
_PUBLIC_STEP_FIELDS = (
    "agent", "phase", "kind", "report_key", "iteration", "round_number",
    "status", "summary", "tool_name", "captured_at",
)


def _public_agent_steps(steps: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for step in sort_agent_steps(steps or []):
        clean = {k: step[k] for k in _PUBLIC_STEP_FIELDS if k in step}
        # A failed step's output is the fallback text built from the
        # exception (e.g. "(Market summary unavailable: <raw error>)"), so it
        # leaks the same thing extra.error does. Only keep real output.
        if step.get("status") != "failed" and "output_preview" in step:
            clean["output_preview"] = step["output_preview"]
        out.append(clean)
    return out


def _public_ticker_reports(reports: Dict[str, Any]) -> Dict[str, Any]:
    """Ticker reports carry per-report agent_steps with the same prompt/error fields."""
    out: Dict[str, Any] = {}
    for key, report in reports.items():
        if isinstance(report, dict) and "agent_steps" in report:
            report = {**report, "agent_steps": _public_agent_steps(report.get("agent_steps"))}
        out[key] = report
    return out


def _resolve_ticker(db: Session, ex: Execution) -> Dict[str, Any]:
    """Build shared response for execution_type=ticker (stock analysis run)."""
    gw = get_data_gateway()
    reports = gw.get_reports_with_scores(ex.id, execution_type="ticker")
    if not reports:
        raise HTTPException(status_code=404, detail="Report not found")
    ticker = (ex.subject_id or "").upper()
    report_date = ex.created_at.strftime("%Y-%m-%d") if ex.created_at else None
    company_name: str | None = None
    try:
        info = gw.get_company_info(ticker)
        if info and isinstance(info, dict):
            company_name = info.get("name") or None
    except Exception:
        pass
    return {
        "type": "ticker",
        "ticker": ticker,
        "company_name": company_name,
        "execution_id": ex.id,
        "report_date": report_date,
        "reports": _public_ticker_reports(reports),
    }


def _resolve_daily_digest(db: Session, ex: Execution) -> Dict[str, Any]:
    """Build shared response for execution_type=daily_digest (User Daily Brief)."""
    report = (
        db.query(Report)
        .filter(
            Report.execution_id == ex.id,
            Report.report_type == "daily_digest",
        )
        .first()
    )
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    meta: Dict[str, Any] = {}
    if report.metadata_json:
        try:
            meta = json.loads(report.metadata_json) or {}
        except Exception:
            pass
    return {
        "type": "digest",
        "execution_id": ex.id,
        "narrative": report.content or "",
        "what_to_watch": meta.get("what_to_watch") or "",
        "digest_date": meta.get("digest_date") or "",
        "span_type": meta.get("span_type") or "daily",
        "span_label": meta.get("span_label") or "Daily",
        "priority_tickers": meta.get("priority_tickers") or [],
        "references": meta.get("references"),
        "resources": meta.get("resources"),
        "agent_steps": _public_agent_steps(meta.get("agent_steps")),
        "important_events": meta.get("important_events") or [],
    }


# Registry: execution_type -> resolver(db, execution) -> response dict.
# To support a new report kind: add a resolver and register it here; frontend may need a view for the new type.
_SHARE_RESOLVERS: Dict[str, Callable[[Session, Execution], Dict[str, Any]]] = {
    "ticker": _resolve_ticker,
    "daily_digest": _resolve_daily_digest,
}


@router.get(
    "/{token}",
    summary="Resolve a share link",
    response_description="Report data. Shape depends on the report kind -- see the two 200 examples.",
    responses={
        200: {
            "content": {
                "application/json": {
                    "examples": {
                        "ticker": {
                            "summary": "Ticker analysis report",
                            "value": {
                                "type": "ticker",
                                "ticker": "AAPL",
                                "company_name": "Apple Inc.",
                                "execution_id": 1234,
                                "report_date": "2026-08-28",
                                "reports": {"final_trade_decision": "BUY..."},
                            },
                        },
                        "digest": {
                            "summary": "Daily/weekly digest",
                            "value": {
                                "type": "digest",
                                "execution_id": 5678,
                                "narrative": "Markets were mixed today...",
                                "what_to_watch": "Fed minutes tomorrow.",
                                "digest_date": "2026-08-28",
                                "span_type": "daily",
                                "span_label": "Daily",
                                "priority_tickers": ["AAPL", "MSFT"],
                                "references": None,
                                "resources": None,
                                "agent_steps": [],
                                "important_events": [],
                            },
                        },
                    }
                }
            }
        },
        404: {
            "content": {
                "application/json": {
                    "example": {"detail": "Invalid or expired link"}
                }
            }
        },
    },
)
async def get_shared_report(token: str):
    """
    Resolve a share token to report data. No authentication required.
    Works for any report kind (ticker analysis, daily brief, etc.) registered in the resolver map.
    """
    execution_id = decode_share_token(token)
    if execution_id is None:
        raise HTTPException(status_code=404, detail="Invalid or expired link")

    db = SessionLocal()
    try:
        ex = db.query(Execution).filter(Execution.id == execution_id).first()
        if not ex:
            raise HTTPException(status_code=404, detail="Report not found")

        resolver = _SHARE_RESOLVERS.get(ex.execution_type)
        if not resolver:
            raise HTTPException(
                status_code=404,
                detail=f"Share not supported for report type: {ex.execution_type}",
            )
        return resolver(db, ex)
    finally:
        db.close()
