"""Report-building helpers shared by AnalysisService and run_analysis_standalone.

These used to live twice: once inside AnalysisService's run closure and once as a hand
copy in the standalone runner. The copies drifted -- the standalone one never gained the
event signal, so a manual standalone run saved a trader_investment_plan without
event_score and the event monitor then skipped that ticker as "no baseline". Keeping a
single copy here means both paths save the same report metadata.

Per-run values that the closures used to capture (analysis_run_id, ticker, the takeaway
cache) are plain parameters, so callers bind them with functools.partial.
"""

import logging
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ai_engine.tradingagents.agents.utils.trace_utils import sort_agent_steps

logger = logging.getLogger(__name__)

# Agents that start together when the last analyst report lands and finish together on
# judge_decision. One shared list because each runner kept its own and they drifted: the
# web runner never marked Neutral completed, the standalone one never set it in_progress.
DEBATE_AGENTS = ("Bull Researcher", "Bear Researcher", "Neutral Researcher", "Research Manager")


def progress_log(msg: str) -> None:
    """Print a progress line to stderr with timestamp."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[Progress]:\t {ts} - {msg}", file=sys.stderr, flush=True)


def extract_content_string(content) -> str:
    """Flatten LangChain message content (str or list of content blocks) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    text_parts.append(item.get("text", ""))
                elif item.get("type") == "tool_use":
                    text_parts.append(f"[Tool: {item.get('name', 'unknown')}]")
            else:
                text_parts.append(str(item))
        return " ".join(text_parts)
    return str(content)


def normalize_takeaway_list(val) -> list:
    """Non-empty strings only, max 5 (from graph structured fields or similar)."""
    if not val:
        return []
    if not isinstance(val, (list, tuple)):
        return []
    return [str(x).strip() for x in val if x and str(x).strip()][:5]


# Saved report type -> AgentState key produced by the graph (avoid a second LLM for takeaways).
REPORT_TO_STATE_TAKEAWAYS_KEY = {
    "market_report": "market_key_takeaways",
    "sentiment_report": "sentiment_key_takeaways",
    "fundamentals_report": "fundamentals_key_takeaways",
    "technical_report": "technical_key_takeaways",
    "sec_report": "sec_key_takeaways",
    "valuation_report": "valuation_key_takeaways",
    "investment_plan": "investment_plan_key_takeaways",
    "trader_investment_plan": "trader_key_takeaways",
    "final_trade_decision": "final_report_key_takeaways",
}


def apply_llm_usage(meta: Dict[str, Any], usage: Optional[Dict[str, Any]]) -> None:
    """Copy one report's LLM usage into its metadata, in place.

    per_call must come along: cost_facts splits cost by model from it. The standalone
    runner's hand copy used to skip it, so standalone runs lost the per-model split.
    """
    if not usage:
        return
    meta["input_tokens"] = usage.get("input_tokens")
    meta["output_tokens"] = usage.get("output_tokens")
    meta["total_tokens"] = usage.get("total_tokens")
    meta["cost_usd"] = usage.get("cost_usd")
    meta["per_call"] = usage.get("per_call", [])


def build_report_json(
    content,
    score,
    score_label,
    key_takeaways_list,
    *,
    analysis_date,
    generated_at,
    models_used,
    **extra,
) -> Dict[str, Any]:
    meta = {"score_label": score_label or "Score", "analysis_date": analysis_date, "generated_at": generated_at, "models_used": models_used}
    if score is not None:
        meta["score"] = score
    if key_takeaways_list:
        meta["key_takeaways"] = [str(t or "").strip() for t in key_takeaways_list[:5] if t]
    meta.update({k: v for k, v in extra.items() if v is not None})
    return {"metadata": meta, "content": content or ""}


def build_saved_report(
    content,
    score,
    score_label,
    key_takeaways_list,
    *,
    llm_usage: Optional[Dict[str, Any]] = None,
    resources: Optional[List[Dict[str, Any]]] = None,
    agent_steps: Optional[List[Dict[str, Any]]] = None,
    analysis_date,
    generated_at,
    models_used,
    **extra,
) -> Tuple[str, Dict[str, Any]]:
    """Return (content, metadata) exactly as both runners pass them to save_report.

    Each runner's _write_report used to assemble this by hand, and the copies drifted
    (the standalone one dropped per_call). resources=None means "leave the key out",
    while agent_steps is always stored, matching what both copies did.
    """
    data = build_report_json(
        content,
        score,
        score_label,
        key_takeaways_list,
        analysis_date=analysis_date,
        generated_at=generated_at,
        models_used=models_used,
        **extra,
    )
    meta = data["metadata"]
    apply_llm_usage(meta, llm_usage)
    if resources is not None:
        meta["resources"] = resources
    meta["agent_steps"] = agent_steps
    return data["content"], meta


def build_investment_plan_metadata(
    chunk: Dict[str, Any],
    content,
    takeaways,
    quote_meta: Optional[Dict[str, Any]],
    *,
    analysis_date,
    generated_at,
    models_used,
) -> Tuple[Optional[str], Optional[float], Dict[str, Any]]:
    """Return (recommendation, confidence, flat metadata) for the investment_plan report.

    Both runners used to build this by hand and drifted: the standalone copy never set
    recommendation_missing_reason (SKILL.md promises it when the call is null) and once
    saved everything under metadata.metadata (T-301).
    """
    quote_meta = quote_meta or {}
    # The Research Manager's conviction score (1-5) drives confidence.
    rec_score = chunk.get("recommendation_score")
    # No HOLD default: when the Research Manager's structured call fails it falls back
    # to plain text with recommendation=None, and a made-up HOLD would be saved and
    # emailed as if the model had said it.
    recommendation = chunk.get("recommendation") or chunk.get("trader_recommendation") or None
    confidence = (rec_score / 5.0) if rec_score is not None else None
    meta = build_report_json(
        content, rec_score, "Conviction Score", takeaways,
        analysis_date=analysis_date,
        generated_at=generated_at,
        models_used=models_used,
        recommendation=recommendation,
        recommendation_missing_reason="structured_output_failed" if recommendation is None else None,
        confidence=confidence,
        expected_return_pct=chunk.get("expected_return_pct"),
        bear_case_return_pct=chunk.get("bear_case_return_pct"),
        bull_case_return_pct=chunk.get("bull_case_return_pct"),
        current_price=quote_meta.get("current_price"),
        currency=quote_meta.get("currency"),
    )["metadata"]
    apply_llm_usage(meta, (chunk.get("report_usage") or {}).get("investment_plan"))
    meta["resources"] = get_report_resources(chunk, "investment_plan")
    meta["agent_steps"] = get_report_agent_steps(chunk, "investment_plan")
    meta["bull_viewpoint"] = chunk.get("bull_summary") or []
    meta["bear_viewpoint"] = chunk.get("bear_summary") or []
    meta["neutral_viewpoint"] = chunk.get("neutral_summary") or []
    return recommendation, confidence, meta


# Valuation Analyst outputs copied from the graph chunk into the valuation_report's
# metadata. Both runners read this one list so a new field can't be saved by
# analysis_service and silently dropped by the standalone runner (or the reverse).
VALUATION_REPORT_FIELDS: Tuple[str, ...] = (
    "fair_value_bear",
    "fair_value_base",
    "fair_value_bull",
    "current_discount_pct",
    "valuation_conviction",
    "valuation_key_assumptions",
    "valuation_summary",
    "valuation_bridge",
    "valuation_sensitivity",
    "dcf",
    "pe_comps",
    "ev_ebitda",
)


def valuation_extra(chunk: Dict[str, Any], key: str) -> Dict[str, Any]:
    """Valuation fields to pass to _write_report for `key`; empty unless it is valuation_report.

    build_report_json drops None extras, so returning {} for other reports matches the
    old hand-written calls that passed each field as None.
    """
    if key != "valuation_report":
        return {}
    return {field: chunk.get(field) for field in VALUATION_REPORT_FIELDS}


def trader_report_kwargs(chunk: Dict[str, Any], event_meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Keyword arguments both runners pass to _write_report for trader_investment_plan.

    The standalone runner's hand-written call never passed tps_plan, so hand-run reports
    lost the entry/stop/target plan that report_service and the chat agent's
    platform_reports tool read. When the Trader withholds a plan (T-265) it emits an
    empty trader_tps_plan and puts the reason in the report text, the takeaways and the
    agent step's tps_withheld_reason; tps_plan is then None here, never "", and the reason
    reaches the saved report through content and agent_steps in both runners.
    """
    event_meta = event_meta or {}
    return {
        "llm_usage": (chunk.get("report_usage") or {}).get("trader_investment_plan"),
        "recommendation": chunk.get("trader_recommendation"),
        "tps_plan": chunk.get("trader_tps_plan") or None,
        "resources": get_report_resources(chunk, "trader_investment_plan"),
        "chunk": chunk,
        # Trader is the terminal node, so this report exists on every completed run --
        # the one place the event monitor can reliably find the signal, and it skips
        # tickers whose trader report lacks it.
        "event_score": event_meta.get("event_score"),
        "dominant_events": event_meta.get("dominant_events"),
    }


def get_analysis_quote_meta(ticker: str) -> Dict[str, Any]:
    try:
        from data_layer import get_data_gateway
        quote = get_data_gateway().get_quote(ticker)
    except Exception:
        return {}
    if not isinstance(quote, dict):
        return {}
    current_price = quote.get("current_price")
    currency = quote.get("currency")
    meta: Dict[str, Any] = {}
    if isinstance(current_price, (int, float)):
        meta["current_price"] = float(current_price)
    if isinstance(currency, str) and currency.strip():
        meta["currency"] = currency.strip().upper()
    return meta


def get_analysis_event_meta(ticker: str, analysis_date: str) -> Dict[str, Any]:
    """Deterministic event signal as of this analysis, for the event monitor.

    Recorded now because it cannot be recomputed later: extract_price_technical_events
    windows its *events* by end_date but derives prefix stats and 52-week extremes from
    every bar it is handed, so replaying a past date leaks the future.
    """
    try:
        from data_layer import get_data_gateway
        from processing import get_ticker_event_summary
        summary = get_ticker_event_summary(get_data_gateway(), ticker, as_of_date=analysis_date)
    except Exception as e:
        logger.warning("Failed to read event signal for %s: %s", ticker, e)
        return {}
    if summary.event_score is None:
        # Price history couldn't be loaded. Stamping 0.0 here would become the event
        # monitor's baseline and make the next real score look like a spike, so record
        # nothing and let the monitor skip this ticker as "no baseline".
        logger.warning("Event signal unavailable for %s: %s", ticker, getattr(summary, "error", None))
        return {}
    return {
        "event_score": float(summary.event_score),
        "dominant_events": list(summary.dominant_events or []),
    }


def get_or_extract_takeaways(
    report_takeaways: Dict[str, list],
    report_key,
    content,
    chunk=None,
    *,
    analysis_run_id,
) -> list:
    """Use structured takeaways from graph state only; no content scraping or extra LLM.

    ``report_takeaways`` is the per-run cache, filled in place.
    """
    if report_key in report_takeaways:
        logger.info(
            "Key takeaways extraction skipped (cached) analysis_run_id=%s report_type=%s",
            analysis_run_id, report_key,
        )
        return report_takeaways[report_key]
    state_key = REPORT_TO_STATE_TAKEAWAYS_KEY.get(report_key)
    if chunk is not None and state_key:
        preferred = normalize_takeaway_list(chunk.get(state_key))
        if preferred:
            report_takeaways[report_key] = preferred
            logger.info(
                "Key takeaways from graph state analysis_run_id=%s report_type=%s items=%s",
                analysis_run_id, report_key, len(preferred),
            )
            return preferred
    takeaways: list = []
    report_takeaways[report_key] = takeaways
    return takeaways


def get_report_resources(
    chunk: Optional[Dict[str, Any]],
    report_key: str,
) -> List[Dict[str, Any]]:
    if not isinstance(chunk, dict):
        return []
    by_report = chunk.get("report_resources_by_report")
    if isinstance(by_report, dict):
        specific = by_report.get(report_key)
        if isinstance(specific, list):
            return specific
    resources = chunk.get("report_resources")
    return resources if isinstance(resources, list) else []


def get_report_agent_steps(
    chunk: Optional[Dict[str, Any]],
    report_key: str,
) -> List[Dict[str, Any]]:
    if not isinstance(chunk, dict):
        return []
    by_report = chunk.get("report_steps_by_report")
    if isinstance(by_report, dict):
        specific = by_report.get(report_key)
        if isinstance(specific, list):
            return sort_agent_steps(specific)
    return []
