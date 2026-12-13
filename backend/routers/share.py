"""
Public share endpoint: resolve token to report data (no auth).

Token encodes execution_id only. Report type is determined from Execution.execution_type.
Resolvers are registered per execution_type; add a new resolver to support a new report kind.
"""

import asyncio
import json
from typing import Any, Callable, Dict, List

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from ai_engine.tradingagents.agents.utils.trace_utils import preview_text
from database import SessionLocal
from data_layer import get_data_gateway
from models.db_models import Execution, Report
from routers._public_report import (
    is_public_url,
    public_agent_steps,
    public_resource_base,
    public_resources,
)
from services.share_service import decode_share_token

router = APIRouter(prefix="/api/share", tags=["Share Links"])

# This route needs no login. Steps and resources are cut down with the
# allowlists in _public_report (shared with the public ticker routes); we keep
# the step list itself so the shared page still shows the timeline of which
# agents ran and what they concluded.
_public_agent_steps = public_agent_steps
_public_resource_base = public_resource_base
_is_public_url = is_public_url


def _public_ticker_reports(reports: Dict[str, Any]) -> Dict[str, Any]:
    """Ticker reports carry per-report agent_steps with the same prompt/error fields."""
    out: Dict[str, Any] = {}
    for key, report in reports.items():
        if isinstance(report, dict):
            report = {k: v for k, v in report.items() if k not in _PRIVATE_TICKER_REPORT_FIELDS}
            if "agent_steps" in report:
                report["agent_steps"] = _public_agent_steps(report.get("agent_steps"))
            # Each resource carries the raw tool output (build_tool_resource_snapshots
            # in self_contained_analyst.py). When a tool failed that output is the
            # error text, e.g. requests' "500 Server Error for url: <INFO_SERVICE_URL>".
            # We drop the outputs rather than try to spot errors in them; the page
            # still shows each resource's title, link and description.
            if "resources" in report:
                report["resources"] = public_resources(report.get("resources"))
        out[key] = report
    return out


# Brief resources are snapshots of everything the digest workflow could see,
# which is more than the brief itself shows (see _build_digest_resources in
# ai_engine/briefing_agent/runner.py). Same allowlist rule as steps: only the
# resource types listed here are shared, so a new type stays private.
#   - recent_digest_briefs holds the full text of up to 5 earlier private
#     briefs. Never shared, so it is simply not listed.
#   - digest_market_context.portfolio_tickers is the owner's whole watchlist;
#     we cut it down to the tickers the shared brief already names.
#   - digest_ticker_context is a market-data snapshot per ticker; only kept
#     for tickers the brief names.
# Keys of a digest_ticker_context snapshot (_build_ticker_resource_snapshot in
# ai_engine/briefing_agent/runner.py) that are market data anyone may see. A
# key added there later stays private until it is listed here.
# platform_reports is listed but is cleaned separately: it is the full stock
# analysis (get_reports_with_scores), with the same prompts, raw errors and
# cost fields the ticker share route strips.
# attention_score is our internal ranking of the owner's watchlist and
# share_url is a share token for a separate report; neither is market data.
_PUBLIC_TICKER_SNAPSHOT_FIELDS = (
    "ticker", "quote", "returns_1d", "returns_5d", "returns_span",
    "abnormal_signal", "event_summary", "event_score", "news", "fundamentals",
    "analyst_recommendation", "insider_transactions", "future_events", "indicators",
    "sector_industry", "peer_context", "polymarket_markets",
)
# These snapshot parts hold an "error" key with str(exc) when a fetch failed,
# which can include internal service URLs.
_SNAPSHOT_FIELDS_WITH_ERROR = ("news", "fundamentals", "event_summary")
_PUBLIC_MARKET_CONTEXT_FIELDS = ("market_movers", "global_news", "web_search_snippet")
_PUBLIC_REFERENCE_FIELDS = ("label", "url", "source")
# Report fields that are cost data; the share page never shows them
# (canViewCost=false) and the public ticker route drops them too.
_PRIVATE_TICKER_REPORT_FIELDS = ("cost_usd", "input_tokens", "output_tokens", "total_tokens")


def _shown_tickers(priority: Any) -> List[str]:
    if not isinstance(priority, list):
        return []
    return [t.strip().upper() for t in priority if isinstance(t, str) and t.strip()]


def _public_digest_resources(resources: Any, shown: List[str]) -> List[Dict[str, Any]]:
    shown_set = set(shown)
    out: List[Dict[str, Any]] = []
    for res in resources if isinstance(resources, list) else []:
        if not isinstance(res, dict):
            continue
        kind = res.get("type")
        if kind == "digest_ticker_context":
            ticker = res.get("ticker")
            if not isinstance(ticker, str) or ticker.strip().upper() not in shown_set:
                continue
            clean = _public_resource_base(res)
            output = res.get("tool_output")
            if isinstance(output, dict):
                public_output = {k: output[k] for k in _PUBLIC_TICKER_SNAPSHOT_FIELDS if k in output}
                for k in _SNAPSHOT_FIELDS_WITH_ERROR:
                    if isinstance(public_output.get(k), dict):
                        public_output[k] = {kk: v for kk, v in public_output[k].items() if kk != "error"}
                reports = output.get("platform_reports")
                if isinstance(reports, dict):
                    public_output["platform_reports"] = _public_ticker_reports(reports)
                clean["tool_output"] = public_output
                # Rebuilt from the cleaned output: the stored preview is a text
                # dump of the full snapshot, prompts and cost data included.
                clean["tool_output_preview"] = preview_text(public_output)
            out.append(clean)
        elif kind == "digest_market_context":
            clean = _public_resource_base(res)
            output = res.get("tool_output")
            if isinstance(output, dict):
                public_output = {k: output[k] for k in _PUBLIC_MARKET_CONTEXT_FIELDS if k in output}
                public_output["portfolio_tickers"] = [
                    t for t in _shown_tickers(output.get("portfolio_tickers")) if t in shown_set
                ]
                public_output["priority_tickers"] = list(shown)
                clean["tool_output"] = public_output
                # Rebuilt from the cleaned output: the stored preview is a
                # text dump of the full snapshot, watchlist included.
                clean["tool_output_preview"] = preview_text(public_output)
            out.append(clean)
    return out


def _public_references(refs: Any) -> List[Dict[str, Any]] | None:
    if not isinstance(refs, list):
        return None
    out: List[Dict[str, Any]] = []
    for r in refs:
        if not isinstance(r, dict):
            continue
        clean = {k: r[k] for k in _PUBLIC_REFERENCE_FIELDS if k in r}
        if "url" in clean and not _is_public_url(clean["url"]):
            del clean["url"]
        out.append(clean)
    return out


def _public_important_events(events: Any, shown: List[str]) -> List[Any]:
    # The runner only builds events for priority tickers; this keeps it that
    # way if that ever changes. Events with no ticker are market-wide.
    shown_set = set(shown)
    out: List[Any] = []
    for ev in events if isinstance(events, list) else []:
        ticker = ev.get("ticker") if isinstance(ev, dict) else None
        if isinstance(ticker, str) and ticker.strip().upper() not in shown_set:
            continue
        out.append(ev)
    return out


def _resolve_ticker(db: Session, ex: Execution) -> Dict[str, Any]:
    """Build shared response for execution_type=ticker (stock analysis run)."""
    # Callers must have checked ex.status == "completed" first; see
    # _build_shared_response.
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
    if not isinstance(meta, dict):
        meta = {}
    shown = _shown_tickers(meta.get("priority_tickers"))
    return {
        "type": "digest",
        "execution_id": ex.id,
        "narrative": report.content or "",
        "what_to_watch": meta.get("what_to_watch") or "",
        "digest_date": meta.get("digest_date") or "",
        "span_type": meta.get("span_type") or "daily",
        "span_label": meta.get("span_label") or "Daily",
        "priority_tickers": meta.get("priority_tickers") or [],
        "references": _public_references(meta.get("references")),
        "resources": _public_digest_resources(meta.get("resources"), shown) if meta.get("resources") is not None else None,
        "agent_steps": _public_agent_steps(meta.get("agent_steps")),
        "important_events": _public_important_events(meta.get("important_events"), shown),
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
    # Building the response is blocking work: DB queries, and for ticker runs
    # get_company_info, which on a cache miss makes up to two Yahoo calls with
    # a 30 s timeout (and since T-275 an outage is not cached, so every view
    # retries). The backend runs one uvicorn process, so doing this inline
    # would make every other request wait on Yahoo.
    return await asyncio.to_thread(_build_shared_response, execution_id)


def _build_shared_response(execution_id: int) -> Dict[str, Any]:
    db = SessionLocal()
    try:
        ex = db.query(Execution).filter(Execution.id == execution_id).first()
        if not ex:
            raise HTTPException(status_code=404, detail="Report not found")

        # A failed or still-running ticker run has only some analyst sections
        # and no final decision, and a failed one may already be refunded.
        # Shown publicly it would look like a finished report, so it answers
        # exactly like a missing one (same 404, same detail) and the link
        # reveals nothing about the run. Checked here, on the real DB row,
        # rather than in _resolve_ticker so the check cannot be skipped by a
        # caller and no resolver has to remember it.
        if ex.execution_type == "ticker" and ex.status != "completed":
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
