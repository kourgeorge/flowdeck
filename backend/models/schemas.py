"""Pydantic models for API schemas."""

from pydantic import BaseModel, field_validator
from typing import Optional, List, Dict, Any
from datetime import datetime

from ai_engine.processing.numbers import to_finite_float
from processing.event import TickerEventSummary


def _sanitize_float(v: Optional[float]) -> Optional[float]:
    """Replace NaN/Inf float values with None to keep JSON serialization valid."""
    if isinstance(v, bool):
        v = float(v)
    return to_finite_float(v)


# --- Structured insights layer ---

class ParsedRecommendation(BaseModel):
    """Structured recommendation parsed from a report (replaces raw regex dict)."""
    recommendation: str  # "BUY", "SELL", "HOLD"
    confidence: Optional[float] = None
    source: str  # e.g. "final_trade_decision", "trader_investment_plan", "general_parsing"


class ReportInsight(BaseModel):
    """Structured metadata for a single report: scores, recommendation, takeaways, staleness."""
    content: Optional[str] = None
    score: Optional[int] = None
    score_label: Optional[str] = None
    recommendation: Optional[ParsedRecommendation] = None
    key_takeaways: List[str] = []
    analysis_date: Optional[str] = None  # date the analysis was run (e.g. YYYY-MM-DD)
    generated_at: Optional[str] = None   # ISO datetime when report was generated
    days_ago: Optional[int] = None     # computed: report age in days for staleness display


class TickerQuote(BaseModel):
    """Real-time market quote data."""
    ticker: str
    current_price: float
    # None when the real previous close is unknown (e.g. a ticker with a single daily bar):
    # a guessed 0.00% reads as a real flat day to users and agents (T-186).
    daily_change: Optional[float] = None
    daily_change_percent: Optional[float] = None
    bid_price: Optional[float] = None
    ask_price: Optional[float] = None
    bid_size: Optional[int] = None
    ask_size: Optional[int] = None
    volume: Optional[int] = None
    previous_close: Optional[float] = None
    day_high: Optional[float] = None
    day_low: Optional[float] = None
    fifty_two_week_high: Optional[float] = None
    fifty_two_week_low: Optional[float] = None
    market_status: str  # "OPEN", "CLOSED", "PRE_MARKET", "AFTER_HOURS"
    last_update_time: datetime
    currency: Optional[str] = None  # e.g. "USD", "ILS", "ILA" for display

    @field_validator(
        'bid_price', 'ask_price', 'previous_close', 'daily_change', 'daily_change_percent',
        'day_high', 'day_low', 'fifty_two_week_high', 'fifty_two_week_low',
        mode='before',
    )
    @classmethod
    def sanitize_optional_floats(cls, v):
        """Replace NaN/Inf with None for optional float fields."""
        return _sanitize_float(v)

    @field_validator('current_price', mode='before')
    @classmethod
    def sanitize_required_floats(cls, v):
        """Replace NaN/Inf with 0.0 for required float fields."""
        result = _sanitize_float(v)
        return result if result is not None else 0.0


class Recommendation(BaseModel):
    """Ticker recommendation data."""
    recommendation: str  # "BUY", "SELL", "HOLD"
    confidence: Optional[float] = None
    source: str  # "investment_plan", "final_trade_decision" (historical), or "trader_investment_plan"
    date: str


class ReportScoreSummary(BaseModel):
    """AI analysis score summary for a single report (for list view)."""
    score: Optional[int] = None
    score_label: Optional[str] = None


class TickerWidget(BaseModel):
    """Widget data for homepage."""
    ticker: str
    name: Optional[str] = None  # Company full name (e.g. "JFrog Ltd.")
    current_price: float
    # Mirrors TickerQuote: None means the day's change is unknown, not flat.
    daily_change: Optional[float] = None
    daily_change_percent: Optional[float] = None
    recommendation: Optional[str] = None  # "BUY", "SELL", "HOLD"
    confidence: Optional[float] = None  # 0-1 from AI (score/5)
    report_date: Optional[str] = None
    has_report: bool = False
    market_status: str = "UNKNOWN"
    # AI analysis scores by report type (e.g. investment_plan, final_trade_decision) for list view
    report_scores: Optional[Dict[str, ReportScoreSummary]] = None
    # True when ticker is in MAJOR_STOCKS (only set when widgets requested without explicit tickers)
    is_major: Optional[bool] = None
    currency: Optional[str] = None  # e.g. "USD", "ILS" for price display
    dominant_events: Optional[List[str]] = None
    event_count: Optional[int] = None
    # Same meaning as /event-summaries available/error: None = not computed yet (loading or
    # include_events=false), False = unavailable/failed, True = the counts are real.
    events_available: Optional[bool] = None
    events_error: Optional[str] = None

    @field_validator('confidence', 'daily_change', 'daily_change_percent', mode='before')
    @classmethod
    def sanitize_optional_floats(cls, v):
        return _sanitize_float(v)

    @field_validator('current_price', mode='before')
    @classmethod
    def sanitize_required_floats(cls, v):
        result = _sanitize_float(v)
        return result if result is not None else 0.0


class WidgetsResponse(BaseModel):
    """Response containing multiple ticker widgets. total is set when using only_date with limit (paginated)."""
    widgets: List[TickerWidget]
    total: Optional[int] = None


class TickerEventSummaryLite(BaseModel):
    """Lightweight event summary for list views."""
    dominant_events: Optional[List[str]] = None
    event_count: Optional[int] = None
    # Null counts alone can't tell "unavailable" from "not loaded yet" on the client, so say it outright:
    # False (with a short reason in error) when price history couldn't be loaded or the summary failed.
    available: Optional[bool] = None
    error: Optional[str] = None


class TickerEventSummariesResponse(BaseModel):
    """Batch event-summary response keyed by ticker."""
    summaries: Dict[str, TickerEventSummaryLite]


class TickerEventDetailsResponse(BaseModel):
    """Batch full event-detail response keyed by ticker, for views that need the event list itself."""
    summaries: Dict[str, TickerEventSummary]


class HistoricalAnalysis(BaseModel):
    """Historical analysis data."""
    analysis_run_id: int
    date: str  # display string (e.g. YYYY-MM-DD HH:MM)
    available_reports: List[str]
    recommendation: Optional[str] = None


class RunScoreChange(BaseModel):
    """One section whose score moved between two runs (both scores known)."""
    report_type: str
    name: str
    previous: float
    current: float


class RunSection(BaseModel):
    """A section present in only one of the two compared runs."""
    report_type: str
    name: str


class RunComparison(BaseModel):
    """What changed from the previous completed run to this one.

    Absent (null) when there is no earlier completed run. A score missing in
    either run is not listed; a section in only one run is new / dropped, never
    a change from 0.
    """
    previous_run_id: Optional[int] = None
    previous_date: Optional[str] = None  # YYYY-MM-DD
    previous_call: Optional[str] = None
    current_call: Optional[str] = None
    call_changed: bool = False
    call_unchanged: bool = False  # True only when both runs have a call and it matches
    score_changes: List[RunScoreChange] = []
    new_reports: List[RunSection] = []
    dropped_reports: List[RunSection] = []


class ModelsUsed(BaseModel):
    """AI model names used for this analysis run."""
    provider: Optional[str] = None
    deep_think: Optional[str] = None
    quick_think: Optional[str] = None


class ReportData(BaseModel):
    """Report data with optional score and structured insights."""
    content: Optional[str] = None
    score: Optional[int] = None
    score_label: Optional[str] = None
    key_takeaways: List[str] = []
    analysis_date: Optional[str] = None
    generated_at: Optional[str] = None
    days_ago: Optional[int] = None
    models_used: Optional[ModelsUsed] = None
    bull_viewpoint: Optional[List[str]] = None
    bear_viewpoint: Optional[List[str]] = None
    risky_viewpoint: Optional[List[str]] = None
    safe_viewpoint: Optional[List[str]] = None
    neutral_viewpoint: Optional[List[str]] = None
    tps_plan: Optional[str] = None
    # side/entry/stop/tp1 read from tps_plan (trader.tps_levels); None with no plan.
    tps_levels: Optional[Dict[str, Any]] = None
    # Sources used for this report (news, SEC, Reddit, etc.)
    resources: Optional[List[Dict[str, Any]]] = None
    # Persisted agent execution trace for this report (tool calls, debate turns, synthesis steps).
    agent_steps: Optional[List[Dict[str, Any]]] = None
    # Return scenarios (typically on investment_plan report; used for historical run header)
    expected_return_pct: Optional[float] = None
    bear_case_return_pct: Optional[float] = None
    bull_case_return_pct: Optional[float] = None
    current_price: Optional[float] = None
    currency: Optional[str] = None
    fair_value_bear: Optional[float] = None
    fair_value_base: Optional[float] = None
    fair_value_bull: Optional[float] = None
    current_discount_pct: Optional[float] = None
    valuation_conviction: Optional[str] = None
    valuation_key_assumptions: Optional[List[str]] = None
    valuation_summary: Optional[Dict[str, Any]] = None
    valuation_bridge: Optional[Dict[str, Any]] = None
    valuation_sensitivity: Optional[Dict[str, Any]] = None
    dcf: Optional[Dict[str, Any]] = None
    pe_comps: Optional[Dict[str, Any]] = None
    ev_ebitda: Optional[Dict[str, Any]] = None

    @field_validator(
        'expected_return_pct', 'bear_case_return_pct', 'bull_case_return_pct', 'current_price',
        'fair_value_bear', 'fair_value_base', 'fair_value_bull', 'current_discount_pct',
        mode='before'
    )
    @classmethod
    def sanitize_return_pcts(cls, v):
        return _sanitize_float(v) if v is not None else None


class TickerPageData(BaseModel):
    """Complete ticker page data."""
    ticker: str
    quote: Optional[TickerQuote] = None
    recommendation: Optional[Recommendation] = None
    report_run_id: Optional[int] = None  # analysis_runs.id for API calls
    report_date: Optional[str] = None  # display string (e.g. YYYY-MM-DD)
    report_days_ago: Optional[int] = None  # staleness: days since report for "Report from X days ago"
    reports: Dict[str, Optional[str]] = {}
    reports_with_scores: Dict[str, ReportData] = {}  # ReportData includes insights (takeaways, dates)
    historical_analyses: List[HistoricalAnalysis] = []
    has_reports: bool = False
    is_generating: bool = False
    generation_analysis_run_id: Optional[int] = None  # AnalysisRun.id for WebSocket/status
    # Agent return expectations (from Research Manager / investment_plan)
    expected_return_pct: Optional[float] = None
    bear_case_return_pct: Optional[float] = None
    bull_case_return_pct: Optional[float] = None
    # Token economy: unique view count and tokens earned for this report run
    report_view_count: Optional[int] = None
    report_earned_tokens: Optional[int] = None
    # Shareable link for this report run (viewable without login)
    share_url: Optional[str] = None
    # Changes since the previous completed run (null for a first run or while generating)
    run_comparison: Optional[RunComparison] = None

    @field_validator('expected_return_pct', 'bear_case_return_pct', 'bull_case_return_pct', mode='before')
    @classmethod
    def sanitize_return_pcts(cls, v):
        return _sanitize_float(v)
