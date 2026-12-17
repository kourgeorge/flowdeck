"""
Runner for the User Daily Brief workflow: build context -> Ticker Interpreter -> Market Interpreter -> Narrative Writer.

Single callable run_digest(user_id, digest_date, db, config) for API or cron integration.
Uses ai_engine.llm_provider for LLM access (same as chat and analysis services).
"""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import threading
from contextvars import ContextVar

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook

from ai_engine.llm_provider import get_config_from_env, get_llm
from ai_engine.llm_usage import (
    LLMUsageRecord,
    compute_cost_usd,
    parse_usage_from_message,
    sum_usage,
)
from ai_engine.tradingagents.agents.utils.trace_utils import json_safe, make_agent_step, preview_text
from ai_engine.processing import build_important_events

from .context_builder import (
    PlatformReportsLoader,
    PortfolioTickersLoader,
    build_digest_context,
    close_as_of,
)
from .agents import (
    run_focus_selector,
    run_ticker_interpreter,
    run_market_interpreter,
    run_recent_briefs_summarizer,
    run_narrative_writer,
)
from . import prompts
from .state import DigestWorkflowState, DigestResult, HistoricalDigestBrief, SpanType

logger = logging.getLogger(__name__)
_RECENT_BRIEFS_LIMIT = 5

# (user_id, db, limit) -> the user's stored (Execution, Report) daily-digest rows, newest
# first. Supplied by the backend (services.digest_service.load_recent_digest_rows)
# because the rows are its database models, and ai_engine may not import them.
RecentDigestsLoader = Callable[[int, Any, int], Iterable[Tuple[Any, Any]]]


class _BriefUsageHandler(BaseCallbackHandler):
    """Collects model and token counts of every LLM call made while a brief runs.

    Replaces langchain_community's get_openai_callback, whose cost comes from its own
    price table: it has no gpt-6.x entry and adds 0 for unknown models while still
    counting tokens, so every brief on gpt-6.1-sol was stored as a known $0.00.
    Pricing here goes through llm_usage, where an unpriced model is None, not 0.
    """

    def __init__(self) -> None:
        self.records: List[LLMUsageRecord] = []
        self._requested_models: Dict[Any, Optional[str]] = {}
        self._lock = threading.Lock()

    def _remember_model(self, run_id: Any, kwargs: Dict[str, Any]) -> None:
        params = kwargs.get("invocation_params") or {}
        model = params.get("model_name") or params.get("model") or params.get("deployment_name")
        with self._lock:
            self._requested_models[run_id] = model

    def on_chat_model_start(self, serialized: Any, messages: Any, *, run_id: Any = None, **kwargs: Any) -> None:
        self._remember_model(run_id, kwargs)

    def on_llm_start(self, serialized: Any, prompts: Any, *, run_id: Any = None, **kwargs: Any) -> None:
        self._remember_model(run_id, kwargs)

    def on_llm_end(self, response: Any, *, run_id: Any = None, **kwargs: Any) -> None:
        with self._lock:
            requested = self._requested_models.pop(run_id, None)
        llm_output = getattr(response, "llm_output", None) or {}
        message = None
        try:
            message = getattr(response.generations[0][0], "message", None)
        except (AttributeError, IndexError, TypeError):
            message = None
        usage = parse_usage_from_message(message) if message is not None else None
        if usage is None:
            token_usage = llm_output.get("token_usage") if isinstance(llm_output, dict) else None
            if not isinstance(token_usage, dict) or token_usage.get("prompt_tokens") is None:
                return  # no usage reported: nothing measured, so nothing to record
            usage = {
                "input_tokens": int(token_usage.get("prompt_tokens") or 0),
                "output_tokens": int(token_usage.get("completion_tokens") or 0),
            }
        response_meta = getattr(message, "response_metadata", None) or {}
        # The model the provider says answered wins over the one requested: a LiteLLM
        # alias can route elsewhere, and the price follows what actually ran.
        model = (
            (response_meta.get("model_name") if isinstance(response_meta, dict) else None)
            or (llm_output.get("model_name") if isinstance(llm_output, dict) else None)
            or requested
        )
        record = LLMUsageRecord(
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cost_usd=compute_cost_usd(model, usage["input_tokens"], usage["output_tokens"]),
            model=model,
        )
        with self._lock:
            self.records.append(record)


_brief_usage_var: ContextVar[Optional[_BriefUsageHandler]] = ContextVar("brief_usage", default=None)
# Like get_openai_callback: LangChain adds the handler in this var to every LLM call
# made in this context, including nested runnables, without passing callbacks around.
register_configure_hook(_brief_usage_var, True)


@contextlib.contextmanager
def _track_brief_usage():
    handler = _BriefUsageHandler()
    token = _brief_usage_var.set(handler)
    try:
        yield handler
    finally:
        _brief_usage_var.reset(token)


def _brief_usage_totals(records: List[LLMUsageRecord]) -> Dict[str, Any]:
    """Usage fields for DigestResult; all None when no call reported usage."""
    if not records:
        return {}
    totals = sum_usage(records)
    return {
        key: totals[key]
        for key in (
            "input_tokens", "output_tokens", "total_tokens", "cost_usd",
            "known_cost_usd", "unknown_cost_calls", "per_call",
        )
        if key in totals
    }


def _parse_date(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d")


def _to_utc_iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def _load_recent_digest_briefs(
    user_id: int,
    db: Any,
    *,
    limit: int = _RECENT_BRIEFS_LIMIT,
    loader: Optional[RecentDigestsLoader] = None,
) -> List[HistoricalDigestBrief]:
    """Load the user's most recent stored digests, newest first.

    Recent briefs are optional context, so without a db or a loader there are none.
    """
    if db is None or loader is None:
        return []

    try:
        rows = loader(user_id, db, max(1, int(limit)))
        briefs: List[HistoricalDigestBrief] = []
        for execution, report in rows:
            metadata: Dict[str, Any] = {}
            if getattr(report, "metadata_json", None):
                try:
                    metadata = json.loads(report.metadata_json) or {}
                except Exception:
                    metadata = {}

            priority_tickers = metadata.get("priority_tickers") or []
            if not isinstance(priority_tickers, list):
                priority_tickers = []

            narrative = str(getattr(report, "content", "") or "").strip()
            what_to_watch = str(metadata.get("what_to_watch") or "").strip()
            if not narrative and not what_to_watch:
                continue

            briefs.append(
                HistoricalDigestBrief(
                    narrative=narrative,
                    what_to_watch=what_to_watch,
                    digest_date=str(metadata.get("digest_date") or "") or None,
                    created_at=_to_utc_iso(getattr(execution, "created_at", None)),
                    span_type=str(metadata.get("span_type") or "daily"),
                    span_label=str(metadata.get("span_label") or "Daily"),
                    priority_tickers=[str(t) for t in priority_tickers if t],
                )
            )
        return briefs
    except Exception as exc:
        logger.warning("Digest: failed to load recent briefs for user_id=%s: %s", user_id, exc)
        return []


def _format_period_label(span_type: SpanType, start_date: Optional[str], end_date: str) -> str:
    if span_type == "daily":
        return "today"
    if span_type == "weekly":
        return "this week"
    if span_type == "custom" and start_date and end_date:
        try:
            start_d = _parse_date(start_date)
            end_d = _parse_date(end_date)
            return f"{start_d.strftime('%b')} {start_d.day}–{end_d.strftime('%b')} {end_d.day}, {end_d.year}"
        except ValueError:
            return f"{start_date} to {end_date}"
    return "this period"


def _format_span_label(span_type: SpanType, start_date: Optional[str], end_date: str) -> str:
    if span_type == "daily":
        return "Daily"
    if span_type == "weekly":
        return "Weekly"
    if span_type == "custom" and start_date and end_date:
        try:
            start_d = _parse_date(start_date)
            end_d = _parse_date(end_date)
            return f"{start_d.strftime('%b')} {start_d.day}–{end_d.strftime('%b')} {end_d.day}, {end_d.year}"
        except ValueError:
            return f"{start_date} – {end_date}"
    return "Custom"


def _append_workflow_step(state: DigestWorkflowState, **kwargs: Any) -> None:
    state.agent_steps.append(make_agent_step(**kwargs))


def _snapshot_price(quote: Dict[str, Any], bars: List[Dict[str, Any]], digest_date: str) -> Optional[float]:
    """Price shown for a ticker on the brief: the live quote for a brief for today,
    the close on the brief's date for a past brief, None for a date past the history.

    A bar dated after digest_date means the brief is for a past date, so the live quote
    would show today's price next to that date's moves. Without bars there is nothing to
    judge by and the live quote stays, as before.
    """
    live = quote.get("current_price") or quote.get("price")
    if not bars:
        return float(live) if live is not None else None
    cutoff = digest_date[:10]
    if any(str(b.get("date") or "")[:10] > cutoff for b in bars):
        return close_as_of(bars, digest_date)
    if close_as_of(bars, digest_date) is None:
        return None
    return float(live) if live is not None else None


def _build_ticker_resource_snapshot(ctx: Any, ticker: str) -> Dict[str, Any]:
    peer_rows = []
    for peer in (getattr(ctx, "peer_tickers", {}) or {}).get(ticker) or []:
        peer_rows.append(
            {
                "ticker": peer,
                "quote": (getattr(ctx, "peer_quotes", {}) or {}).get(peer),
            }
        )
    return {
        "ticker": ticker,
        "attention_score": (getattr(ctx, "attention_scores", {}) or {}).get(ticker),
        "quote": (getattr(ctx, "quotes", {}) or {}).get(ticker),
        "returns_1d": (getattr(ctx, "returns_1d", {}) or {}).get(ticker),
        "returns_5d": (getattr(ctx, "returns_5d", {}) or {}).get(ticker),
        "returns_span": (getattr(ctx, "returns_span", {}) or {}).get(ticker),
        "abnormal_signal": (getattr(ctx, "abnormal_signal", {}) or {}).get(ticker),
        "event_summary": (getattr(ctx, "event_summaries", {}) or {}).get(ticker),
        "event_score": (getattr(ctx, "event_scores", {}) or {}).get(ticker),
        "news": (getattr(ctx, "news", {}) or {}).get(ticker),
        "fundamentals": (getattr(ctx, "fundamentals", {}) or {}).get(ticker),
        "analyst_recommendation": (getattr(ctx, "analyst_rec", {}) or {}).get(ticker),
        "insider_transactions": (getattr(ctx, "insider", {}) or {}).get(ticker),
        "future_events": (getattr(ctx, "future_events", {}) or {}).get(ticker),
        "indicators": (getattr(ctx, "indicators", {}) or {}).get(ticker),
        "platform_reports": (getattr(ctx, "platform_reports", {}) or {}).get(ticker),
        "share_url": (getattr(ctx, "share_urls", {}) or {}).get(ticker),
        "sector_industry": (getattr(ctx, "sector_industry", {}) or {}).get(ticker),
        "peer_context": peer_rows,
        "polymarket_markets": (getattr(ctx, "polymarket_markets", {}) or {}).get(ticker),
    }


def _build_digest_resources(
    state: DigestWorkflowState,
    *,
    captured_at: str,
) -> List[Dict[str, Any]]:
    ctx = state.digest_context
    if ctx is None:
        return []

    resources: List[Dict[str, Any]] = []
    for ticker in ctx.priority_tickers or []:
        snapshot = _build_ticker_resource_snapshot(ctx, ticker)
        resources.append(
            {
                "type": "digest_ticker_context",
                "title": f"{ticker} analysis snapshot",
                "ticker": ticker,
                "description": "Full ticker context available to the digest workflow at analysis time.",
                "tool_name": "digest_ticker_context_snapshot",
                "tool_input": {
                    "ticker": ticker,
                    "curr_date": state.digest_date,
                    "start_date": state.start_date,
                    "end_date": state.end_date,
                },
                "tool_output": json_safe(snapshot),
                "tool_output_preview": preview_text(snapshot),
                "captured_at": captured_at,
            }
        )

    market_snapshot = {
        "portfolio_tickers": ctx.tickers,
        "priority_tickers": ctx.priority_tickers,
        "market_movers": ctx.market_movers,
        "global_news": ctx.global_news,
        "web_search_snippet": ctx.web_search_snippet,
    }
    resources.append(
        {
            "type": "digest_market_context",
            "title": "Market context snapshot",
            "description": "Market-wide context available to the digest workflow at analysis time.",
            "tool_name": "digest_market_context_snapshot",
            "tool_input": {
                "curr_date": state.digest_date,
                "start_date": state.start_date,
                "end_date": state.end_date,
            },
            "tool_output": json_safe(market_snapshot),
            "tool_output_preview": preview_text(market_snapshot),
            "captured_at": captured_at,
        }
    )

    if state.recent_digest_briefs:
        recent_briefs = [brief.model_dump() for brief in state.recent_digest_briefs]
        resources.append(
            {
                "type": "recent_digest_briefs",
                "title": "Recent digest history snapshot",
                "description": "Prior stored briefs used for continuity and anti-repetition context.",
                "tool_name": "digest_recent_briefs_snapshot",
                "tool_input": {"limit": len(state.recent_digest_briefs)},
                "tool_output": json_safe(recent_briefs),
                "tool_output_preview": preview_text(recent_briefs),
                "captured_at": captured_at,
            }
        )

    return resources


def run_digest(
    user_id: int,
    digest_date: str,
    db: Any,
    config: Optional[Dict[str, Any]] = None,
    *,
    max_priority_tickers: int = 5,
    fetcher: Optional[Any] = None,
    user_note: Optional[str] = None,
    narrative_style: Optional[str] = None,
    user_focus_tickers: Optional[list[str]] = None,
    span_type: SpanType = "daily",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    platform_reports_loader: Optional[PlatformReportsLoader] = None,
    portfolio_tickers_loader: Optional[PortfolioTickersLoader] = None,
    recent_digests_loader: Optional[RecentDigestsLoader] = None,
) -> DigestResult:
    """
    Run the full User Daily Brief pipeline and return a DigestResult.

    Steps:
    1. Build DigestContext (algorithmic: portfolio, base data, rank, evidence, reports, market, sector/peer).
    2. Ticker Interpreter (per priority ticker, if any).
    3. Market Interpreter.
    4. Narrative Writer.

    Args:
        user_id: User ID for portfolio and preferences.
        digest_date: Date for the brief (YYYY-MM-DD); for weekly/custom this is the end date.
        db: Database session (for loading subscriptions and report service).
        config: Optional config overrides (llm_provider, deep_think_llm, quick_think_llm, etc.).
        max_priority_tickers: Max number of tickers to analyze in depth (default 5).
        fetcher: Market data source. Required: the backend passes get_info_fetcher(),
            because ai_engine may not import backend services.
        platform_reports_loader: ticker -> (latest platform reports, share URL or None).
            Supplied by the backend; without it the brief has no platform reports.
        portfolio_tickers_loader: (user_id, db) -> subscribed tickers. Required, as in
            build_digest_context; the backend passes services.digest_service.load_portfolio_tickers.
        recent_digests_loader: (user_id, db, limit) -> stored digest rows. The backend passes
            services.digest_service.load_recent_digest_rows; without it there are no recent briefs.
        span_type: 'daily', 'weekly', or 'custom'. Weekly = 7 days ending digest_date.
        start_date: Required for custom; for weekly computed from digest_date.
        end_date: Required for custom; for weekly equals digest_date.

    Returns:
        DigestResult with narrative, what_to_watch, digest_date, priority_tickers, span_type, span_label.
    """
    config = config or {}
    cfg = {**get_config_from_env(), **config}

    # Resolve start/end and labels for span
    end_dt = _parse_date(digest_date)
    if span_type == "weekly":
        start_dt = end_dt - timedelta(days=7)
        start_date = start_dt.strftime("%Y-%m-%d")
        end_date = digest_date
    elif span_type == "custom":
        if not start_date or not end_date:
            span_type = "daily"
            start_date = None
            end_date = digest_date
        else:
            end_date = end_date or digest_date
    else:
        start_date = None
        end_date = digest_date

    period_label = _format_period_label(span_type, start_date, end_date or digest_date)
    span_label = _format_span_label(span_type, start_date, end_date or digest_date)

    span_trading_days: Optional[int] = None
    # Weekly moves are measured from the last close on or before start_date (7 calendar
    # days back); counting 7 bars back reached ~9-11 calendar days and overstated the week.
    span_start_date: Optional[str] = None
    if span_type == "weekly":
        span_trading_days = 7
        span_start_date = start_date
    elif span_type == "custom" and start_date and end_date:
        try:
            sd = _parse_date(start_date)
            ed = _parse_date(end_date)
            span_trading_days = max(1, (ed - sd).days)
        except ValueError:
            span_trading_days = None

    state = DigestWorkflowState(
        user_id=user_id,
        digest_date=digest_date,
        span_type=span_type,
        start_date=start_date,
        end_date=end_date,
        period_label=period_label,
        max_priority_tickers=max_priority_tickers,
        db=db,
        config=cfg,
    )
    state.recent_digest_briefs = _load_recent_digest_briefs(user_id, db, loader=recent_digests_loader)
    if user_note:
        state.user_note = user_note
    if narrative_style:
        state.narrative_style = narrative_style
    if user_focus_tickers:
        seen: set[str] = set()
        cleaned: list[str] = []
        for t in user_focus_tickers:
            if not t:
                continue
            tu = str(t).upper()
            if tu not in seen:
                cleaned.append(tu)
                seen.add(tu)
        if cleaned:
            state.user_focus_tickers = cleaned

    logger.info("Digest: building context for user_id=%s date=%s span=%s", user_id, digest_date, span_type)
    ctx = build_digest_context(
        user_id=user_id,
        digest_date=digest_date,
        max_priority_tickers=max_priority_tickers,
        db=db,
        fetcher=fetcher,
        start_date=start_date,
        end_date=end_date,
        span_trading_days=span_trading_days,
        span_start_date=span_start_date,
        platform_reports_loader=platform_reports_loader,
        portfolio_tickers_loader=portfolio_tickers_loader,
    )
    state.digest_context = ctx
    context_preview = {
        "portfolio_tickers": ctx.tickers,
        "priority_tickers": ctx.priority_tickers,
        "attention_scores": ctx.attention_scores,
    }
    _append_workflow_step(
        state,
        agent="Digest Context Builder",
        phase="data_collection",
        kind="context",
        status="completed",
        summary="Built digest context",
        output_preview=context_preview,
    )
    if not state.narrative_style:
        state.narrative_style = prompts.extract_preferred_style_from_user_context(
            ctx.user_context_snapshot
        )

    quick_llm = get_llm("quick", cfg)
    deep_llm = get_llm("deep", cfg)

    with _track_brief_usage() as usage_handler:
        logger.info("Digest: running focus selector")
        focus_tickers = run_focus_selector(state, quick_llm)
        if focus_tickers:
            ctx.priority_tickers = focus_tickers
        state.resources = _build_digest_resources(
            state,
            captured_at=datetime.now(timezone.utc).isoformat(),
        )

        logger.info("Digest: running ticker interpreter for %d tickers", len(ctx.priority_tickers))
        state.ticker_interpretations = run_ticker_interpreter(state, quick_llm)

        logger.info("Digest: running market interpreter")
        state.market_interpretation = run_market_interpreter(state, quick_llm)

        logger.info("Digest: summarizing recent briefs")
        state.recent_briefs_summary = run_recent_briefs_summarizer(state, quick_llm)

        logger.info("Digest: running narrative writer")
        narrative, what_to_watch = run_narrative_writer(state, deep_llm)

    usage_totals = _brief_usage_totals(usage_handler.records)

    state.digest_narrative = narrative
    state.what_to_watch = what_to_watch

    # Build per-ticker snapshot for UI: actual price and span-aware percent change.
    focus_snapshot: Dict[str, Any] = {}
    try:
        quotes = getattr(ctx, "quotes", {}) or {}
        returns_1d = getattr(ctx, "returns_1d", {}) or {}
        returns_5d = getattr(ctx, "returns_5d", {}) or {}
        returns_span = getattr(ctx, "returns_span", {}) or {}
        ohlcv_history = getattr(ctx, "ohlcv_history", {}) or {}
        for t in ctx.priority_tickers:
            q = quotes.get(t) or {}
            price = _snapshot_price(q, ohlcv_history.get(t) or [], end_date or digest_date)
            name = q.get("name") or q.get("shortName")
            change_pct = None
            if span_type == "daily":
                change_pct = returns_1d.get(t)
            elif span_type == "weekly":
                change_pct = returns_span.get(t)
                if change_pct is None:
                    change_pct = returns_5d.get(t)
            else:
                change_pct = returns_span.get(t)
            focus_snapshot[t] = {
                "name": str(name) if name else None,
                "price": float(price) if price is not None else None,
                "change_pct": float(change_pct) if change_pct is not None else None,
                "span_type": span_type,
            }
    except Exception:
        focus_snapshot = {}

    models_used = {
        "provider": cfg.get("llm_provider"),
        "quick_think": cfg.get("quick_think_llm"),
        "deep_think": cfg.get("deep_think_llm"),
    }
    important_events = build_important_events(
        getattr(ctx, "event_summaries", {}) or {},
        ticker_order=ctx.priority_tickers,
    )

    return DigestResult(
        narrative=state.digest_narrative,
        what_to_watch=state.what_to_watch,
        digest_date=digest_date,
        span_type=span_type,
        span_label=span_label,
        priority_tickers=ctx.priority_tickers,
        important_events=important_events,
        focus_snapshot=focus_snapshot,
        references=state.references,
        resources=state.resources,
        agent_steps=state.agent_steps,
        models_used=models_used,
        **usage_totals,
    )
