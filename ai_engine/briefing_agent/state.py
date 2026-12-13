"""
State models for the User Daily Brief workflow.

DigestContext is the output of the single algorithmic step and the primary input to agents.
Workflow state carries input, DigestContext, and agent outputs through the pipeline.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field
from ai_engine.processing import (
    DetectedEvent,
    ImportantEvent,
    TickerEventSummary,
)

# Span type for the brief: daily (single day), weekly (7 days ending on digest_date), custom (explicit start/end).
SpanType = Literal["daily", "weekly", "custom"]


# ---------------------------------------------------------------------------
# Interpretation outputs (agent-structured)
# ---------------------------------------------------------------------------

class TickerInterpretation(BaseModel):
    """Per-ticker interpretation from the Ticker Interpreter agent."""
    explanation: str = Field(description="What happened for this ticker and why.")
    driver: Literal["company", "sector", "macro", "unclear"] = Field(
        description="Classification of the main driver of the move."
    )
    thesis_comparison: str = Field(
        description="How today's developments compare to the latest FlowDeck thesis from platform reports."
    )
    recommendation: str = Field(
        description=(
            "Clear recommendation for this ticker based on the latest evidence. "
            "Start with BUY, HOLD, or SELL, then explain briefly why."
        )
    )
    available: bool = Field(
        default=True,
        description="False when the interpretation failed and this is only a placeholder.",
    )


class MarketInterpretation(BaseModel):
    """Market-level interpretation from the Market Interpreter agent."""
    summary: str = Field(description="Overall market backdrop summary.")
    relevance_to_portfolio: str = Field(description="Why the market context matters for this portfolio.")


class FocusSelection(BaseModel):
    """Output of the Focus Selector agent."""
    focus_tickers: List[str] = Field(
        description="Ordered list of tickers to focus on in today's brief (subset of the user's portfolio)."
    )


class ReferenceItem(BaseModel):
    """Structured reference item used to ground the daily brief."""
    label: str = Field(
        description="Short human-readable label for the source (e.g. article title or feed name)."
    )
    url: Optional[str] = Field(
        default=None,
        description="Optional URL for the source, if available.",
    )
    source: Optional[str] = Field(
        default=None,
        description="Optional publisher/feed/source name.",
    )
    tickers: Optional[List[str]] = Field(
        default=None,
        description="Related tickers, if any (e.g. ['AAPL', 'MSFT']).",
    )


class HistoricalDigestBrief(BaseModel):
    """Stored brief used as continuity context across runs."""

    narrative: str = Field(default="", description="Narrative body from the previous stored brief.")
    what_to_watch: str = Field(default="", description="What-to-watch section from the previous stored brief.")
    digest_date: Optional[str] = Field(default=None, description="Digest date for the previous brief.")
    created_at: Optional[str] = Field(default=None, description="Creation timestamp for the previous brief.")
    span_type: Optional[str] = Field(default=None, description="Span type for the previous brief.")
    span_label: Optional[str] = Field(default=None, description="Human-readable span label for the previous brief.")
    priority_tickers: List[str] = Field(
        default_factory=list,
        description="Priority tickers covered by the previous brief.",
    )


# ---------------------------------------------------------------------------
# DigestContext (output of build_digest_context)
# ---------------------------------------------------------------------------

class DigestContext(BaseModel):
    """Output of the single algorithmic step. Primary input to digest agents."""

    # Portfolio
    tickers: List[str] = Field(default_factory=list, description="All portfolio tickers.")
    user_context_snapshot: Optional[str] = Field(default=None, description="Optional user profile/preferences snapshot.")

    # Priority (top N by attention score)
    priority_tickers: List[str] = Field(default_factory=list, description="Tickers selected for deep analysis.")
    attention_scores: Dict[str, float] = Field(default_factory=dict, description="ticker -> attention score.")

    # Per-ticker data (for priority_tickers; missing key -> agent can use tools)
    quotes: Dict[str, Optional[Dict[str, Any]]] = Field(default_factory=dict)
    ohlcv_history: Dict[str, List[Dict[str, Any]]] = Field(
        default_factory=dict,
        description="Recent daily OHLCV bars used for deterministic event extraction.",
    )
    returns_1d: Dict[str, Optional[float]] = Field(default_factory=dict)
    returns_5d: Dict[str, Optional[float]] = Field(default_factory=dict)
    returns_span: Dict[str, Optional[float]] = Field(
        default_factory=dict,
        description="Return over the full span (e.g. 7d for weekly). Used for ranking when span is not daily.",
    )
    abnormal_signal: Dict[str, bool] = Field(default_factory=dict)
    event_summaries: Dict[str, TickerEventSummary] = Field(
        default_factory=dict,
        description="ticker -> deterministic event summary extracted from currently available platform data.",
    )
    event_scores: Dict[str, Optional[float]] = Field(
        default_factory=dict,
        description="ticker -> deterministic event score used in ranking; None when event data was unavailable.",
    )

    news: Dict[str, Any] = Field(default_factory=dict)  # ticker -> news payload (e.g. list of articles or str)
    fundamentals: Dict[str, Any] = Field(default_factory=dict)
    analyst_rec: Dict[str, Any] = Field(default_factory=dict)
    insider: Dict[str, Any] = Field(default_factory=dict)
    future_events: Dict[str, Any] = Field(
        default_factory=dict,
        description="ticker -> vendor payload for future events such as earnings/ex-dividend dates.",
    )
    indicators: Dict[str, Any] = Field(default_factory=dict)
    platform_reports: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="ticker -> report_type -> {content, score, key_takeaways, ...}",
    )
    share_urls: Dict[str, str] = Field(
        default_factory=dict,
        description="ticker -> shareable URL for the latest report (viewable without login).",
    )

    sector_industry: Dict[str, Dict[str, str]] = Field(
        default_factory=dict,
        description="ticker -> {sector, industry}.",
    )
    peer_tickers: Dict[str, List[str]] = Field(default_factory=dict, description="ticker -> list of peer tickers.")
    peer_quotes: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="peer ticker -> quote or move summary (for display).",
    )

    # Market-wide
    market_movers: Dict[str, Any] = Field(default_factory=dict, description="Top gainers/losers from get_daily_market_movers.")
    global_news: Any = Field(default=None, description="Global/macro news (list or str).")
    web_search_snippet: Optional[str] = Field(default=None, description="Optional macro/sector snippet from web_search.")

    # Polymarket prediction markets per priority ticker
    polymarket_markets: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "ticker -> /api/polymarket/ticker payload. Only top_markets (question, probability, "
            "change_24h, volume) is meaningful; the service no longer infers an overall sentiment or trend."
        ),
    )

    model_config = {"extra": "allow"}


# ---------------------------------------------------------------------------
# Workflow state (passed along the pipeline)
# ---------------------------------------------------------------------------

class DigestWorkflowState(BaseModel):
    """State passed through the digest pipeline."""

    user_id: int = Field(description="User ID for portfolio and preferences.")
    digest_date: str = Field(description="Date for the digest (YYYY-MM-DD); for weekly/custom this is the end date.")
    span_type: SpanType = Field(
        default="daily",
        description="Time span: daily (single day), weekly (7 days ending digest_date), custom (start_date to end_date).",
    )
    start_date: Optional[str] = Field(default=None, description="Start of span (YYYY-MM-DD). Set for weekly/custom.")
    end_date: Optional[str] = Field(default=None, description="End of span (YYYY-MM-DD). Set for weekly/custom.")
    period_label: str = Field(
        default="today",
        description="Human-readable period for prompts, e.g. 'today', 'this week', 'Mar 6–12, 2025'.",
    )
    max_priority_tickers: int = Field(default=5, ge=1, le=20, description="Max number of tickers to analyze in depth.")
    db: Any = Field(default=None, description="DB session (optional; required for portfolio load).")
    config: Dict[str, Any] = Field(default_factory=dict, description="LLM/config overrides.")
    user_note: Optional[str] = Field(
        default=None,
        description="Optional free-form user input for today's brief (preferences, concerns, focus).",
    )
    user_focus_tickers: Optional[List[str]] = Field(
        default=None,
        description=(
            "Optional explicit list of tickers from the user's portfolio that the brief should focus on. "
            "When provided, this is treated as a strong preference and guides focus selection."
        ),
    )
    narrative_style: Optional[str] = Field(
        default=None,
        description=(
            "Optional style preference for the brief narrative, e.g. "
            "'concise', 'professional', 'technical', 'story-like'. "
            "Used as a soft instruction for the narrative writer."
        ),
    )

    digest_context: Optional[DigestContext] = Field(default=None, description="Set after algorithmic step.")

    ticker_interpretations: Dict[str, TickerInterpretation] = Field(default_factory=dict)
    market_interpretation: Optional[MarketInterpretation] = Field(default=None)
    digest_narrative: str = Field(default="")
    what_to_watch: str = Field(default="")
    references: List[ReferenceItem] = Field(
        default_factory=list,
        description="Structured list of sources used for this brief (news articles, feeds, web snippets, etc.).",
    )
    resources: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Persisted resource snapshots available to the digest workflow at analysis time.",
    )
    agent_steps: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Normalized trajectory records for the digest workflow.",
    )
    recent_digest_briefs: List[HistoricalDigestBrief] = Field(
        default_factory=list,
        description="Most recent stored briefs for this user, newest first.",
    )
    recent_briefs_summary: Optional[str] = Field(
        default=None,
        description="LLM summary of recurring or already-covered points from recent stored briefs.",
    )

    model_config = {"arbitrary_types_allowed": True}


# ---------------------------------------------------------------------------
# Result (for API/script return)
# ---------------------------------------------------------------------------

class DigestResult(BaseModel):
    """Final digest result returned by run_digest."""
    narrative: str = Field(description="Short portfolio-centered digest narrative.")
    what_to_watch: str = Field(description="Short 'what to watch' section.")
    digest_date: str = Field(description="Date of the digest (end date for weekly/custom).")
    span_type: SpanType = Field(default="daily", description="Time span of the brief.")
    span_label: str = Field(
        default="Daily",
        description="Human-readable span for UI, e.g. 'Daily', 'Weekly', 'Mar 6–12, 2025'.",
    )
    priority_tickers: List[str] = Field(default_factory=list, description="Tickers that were analyzed in depth.")
    important_events: List[ImportantEvent] = Field(
        default_factory=list,
        description="Important deterministic events for the selected focus tickers, ordered by importance.",
    )
    focus_snapshot: Dict[str, Any] = Field(
        default_factory=dict,
        description="Per-ticker snapshot used by the brief UI: ticker -> {price, change_pct, span_type}.",
    )
    references: List[ReferenceItem] = Field(
        default_factory=list,
        description="Structured list of sources used for this brief.",
    )
    resources: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Persisted resource snapshots available to the digest workflow at analysis time.",
    )
    agent_steps: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Normalized trajectory records for the digest workflow.",
    )
    # Optional LLM usage metadata (for token accounting / cost analysis)
    input_tokens: Optional[int] = Field(default=None, description="Prompt tokens used by the digest workflow.")
    output_tokens: Optional[int] = Field(default=None, description="Completion tokens used by the digest workflow.")
    total_tokens: Optional[int] = Field(default=None, description="Total tokens used by the digest workflow.")
    cost_usd: Optional[float] = Field(
        default=None,
        description="USD cost of the digest workflow; None when any call's model has no price.",
    )
    known_cost_usd: Optional[float] = Field(
        default=None,
        description="Priced part of the cost, set only when cost_usd is None because some calls were unpriced.",
    )
    unknown_cost_calls: Optional[int] = Field(
        default=None, description="Number of LLM calls whose model has no price (set only when > 0)."
    )
    per_call: Optional[List[Dict[str, Any]]] = Field(
        default=None, description="Per-LLM-call model, tokens and cost, so costs can be split by model."
    )
    models_used: Optional[Dict[str, Any]] = Field(default=None, description="LLM provider and model names used.")
