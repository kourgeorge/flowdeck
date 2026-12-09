export interface ReportScoreSummary {
  score: number | null;
  score_label: string | null;
}

export interface TickerWidget {
  ticker: string;
  name?: string | null;
  current_price: number;
  daily_change: number | null;
  daily_change_percent: number | null;
  recommendation: string | null;
  /** AI confidence 0-1 (from score/5); shown in list as Confidence */
  confidence?: number | null;
  report_date: string | null;
  has_report: boolean;
  market_status: string;
  /** AI analysis scores by report type (e.g. investment_plan, final_trade_decision) for list view */
  report_scores?: Record<string, ReportScoreSummary> | null;
  /** True when ticker is in the major-stocks list (only set when widgets requested without explicit tickers) */
  is_major?: boolean | null;
  /** e.g. "USD", "ILS" for price display */
  currency?: string | null;
  dominant_events?: string[] | null;
  event_count?: number | null;
  /**
   * Copied from /api/tickers/event-summaries `available`. false means the summary was unavailable
   * or failed; unset (with null counts) means it hasn't been fetched yet.
   */
  events_available?: boolean | null;
  /** Short reason when events_available is false. */
  events_error?: string | null;
}

export interface WidgetsResponse {
  widgets: TickerWidget[];
  /** Set when using only_date with limit (paginated recently analyzed). */
  total?: number;
}

export interface TickerEventSummaryLite {
  dominant_events?: string[] | null;
  event_count?: number | null;
  /** false when price history couldn't be loaded or the summary failed; counts are then null. */
  available?: boolean | null;
  /** Short reason when available is false. */
  error?: string | null;
}

export interface TickerEventSummariesResponse {
  summaries: Record<string, TickerEventSummaryLite>;
}

export interface DetectedEvent {
  event_type: string;
  domain: 'price_technical' | 'news_information' | 'fundamental';
  detected_on: string | null;
  window_start: string | null;
  window_end: string | null;
  strength: 'low' | 'medium' | 'high';
  metric_value: number | null;
  threshold_value: number | null;
  metadata: Record<string, any>;
  description?: string;
}

export interface TickerEventSummary {
  ticker: string;
  // null (with available false and an error) when price history couldn't be loaded.
  event_score: number | null;
  available?: boolean;
  events: DetectedEvent[];
  dominant_events: string[];
  event_count: number;
  error?: string;
  /** True when upcoming earnings dates failed to load; an earnings event may be missing from the score. */
  earnings_data_unavailable?: boolean;
  /** Inputs that failed to load without making the whole summary unavailable. */
  warnings?: string[];
}

export interface TickerEventDetailsResponse {
  summaries: Record<string, TickerEventSummary>;
}

export interface TickerQuote {
  ticker: string;
  current_price: number;
  daily_change: number | null;
  daily_change_percent: number | null;
  bid_price: number | null;
  ask_price: number | null;
  bid_size: number | null;
  ask_size: number | null;
  volume: number | null;
  previous_close: number | null;
  day_high: number | null;
  day_low: number | null;
  fifty_two_week_high: number | null;
  fifty_two_week_low: number | null;
  market_status: string;
  last_update_time: string;
  /** e.g. "USD", "ILS", "ILA" for display */
  currency?: string | null;
}

export interface Recommendation {
  recommendation: string;
  confidence: number | null;
  source: string;
  date: string;
}

export interface HistoricalAnalysis {
  analysis_run_id: number;
  date: string;
  available_reports: string[];
  recommendation: string | null;
}

export interface ModelsUsed {
  provider?: string;
  deep_think?: string;
  quick_think?: string;
}

export interface ValuationSensitivityRange {
  parameter_name?: string;
  base_value?: number | null;
  delta_absolute?: number | null;
  delta_percent?: number | null;
  low_value?: number | null;
  high_value?: number | null;
  fair_value_low?: number | null;
  fair_value_high?: number | null;
  fair_value_range_pct?: number | null;
  /** Legacy saved-report fields. */
  delta?: number | null;
  low?: number | null;
  high?: number | null;
}

export type ValuationSensitivity = Partial<Record<
  'fcf_growth_rate' | 'wacc' | 'terminal_growth' | 'exit_multiple',
  ValuationSensitivityRange | null
>>;

export interface ReportData {
  content: string | null;
  score: number | null;
  score_label: string | null;
  key_takeaways?: string[];
  analysis_date?: string | null;
  generated_at?: string | null;
  days_ago?: number | null;
  models_used?: ModelsUsed | null;
  bull_viewpoint?: string[] | null;
  bear_viewpoint?: string[] | null;
  risky_viewpoint?: string[] | null;
  safe_viewpoint?: string[] | null;
  neutral_viewpoint?: string[] | null;
  /** TPS-YAML v0.1 structured trading plan emitted by the Trader agent */
  tps_plan?: string | null;
  agent_steps?: Record<string, unknown>[] | null;
  current_price?: number | null;
  currency?: string | null;
  fair_value_bear?: number | null;
  fair_value_base?: number | null;
  fair_value_bull?: number | null;
  current_discount_pct?: number | null;
  valuation_conviction?: string | null;
  valuation_key_assumptions?: string[] | null;
  valuation_summary?: {
    method_weights?: Record<string, number> | null;
    scenario_weights?: Record<string, number> | null;
    rows?: Array<{
      method: string;
      bear: number;
      base: number;
      bull: number;
      weight: number;
      implied_value: number;
    }> | null;
    weighted_avg?: {
      bear: number;
      base: number;
      bull: number;
      weight: number;
      implied_value: number;
    } | null;
  } | null;
  valuation_bridge?: {
    current_price?: number | null;
    growth_premium?: number | null;
    multiple_expansion?: number | null;
    risk_discount?: number | null;
    fair_value?: number | null;
  } | null;
  valuation_sensitivity?: ValuationSensitivity | null;
}

export interface AnalysisLiveActivity {
  id?: string;
  agent?: string | null;
  kind?: string | null;
  status?: string | null;
  summary?: string | null;
  detail?: string | null;
  tool_name?: string | null;
  captured_at?: string | null;
}

export interface AnalysisTraceStep {
  agent?: string;
  phase?: string;
  kind?: string;
  report_key?: string;
  iteration?: number;
  round_number?: number;
  status?: string;
  summary?: string;
  message_preview?: string;
  output_preview?: string;
  observation_preview?: string;
  tool_name?: string;
  tool_args?: unknown;
  tool_calls?: Array<{ id?: string; name?: string; args?: unknown }>;
  usage?: {
    input_tokens?: number | null;
    output_tokens?: number | null;
    total_tokens?: number | null;
    cost_usd?: number | null;
  } | null;
  extra?: Record<string, unknown> | null;
  captured_at?: string;
}

export interface AnalysisStatus {
  analysis_run_id: number;
  ticker: string;
  date: string | null;
  status: string;
  agent_statuses: Record<string, string>;
  current_agent?: string | null;
  current_agents?: string[] | null;
  live_activities?: AnalysisLiveActivity[] | null;
  live_trace?: AnalysisTraceStep[] | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface TickerPageData {
  ticker: string;
  quote: TickerQuote | null;
  recommendation: Recommendation | null;
  report_run_id: number | null;
  report_date: string | null;
  report_days_ago?: number | null;
  reports: Record<string, string | null>;
  reports_with_scores?: Record<string, ReportData>;
  historical_analyses: HistoricalAnalysis[];
  has_reports: boolean;
  is_generating: boolean;
  generation_analysis_run_id: number | null;
  /** Agent return expectations (base / bear / bull) from Research Manager */
  expected_return_pct?: number | null;
  bear_case_return_pct?: number | null;
  bull_case_return_pct?: number | null;
  /** Token economy: unique view count and tokens earned for this report run */
  report_view_count?: number | null;
  report_earned_tokens?: number | null;
  /** Shareable URL for this report (viewable without login) */
  share_url?: string | null;
}
export interface SimilarTicker {
  ticker: string;
  name: string;
  sector: string | null;
  industry: string | null;
  market_cap: number | null;
  current_price: number | null;
  change_percent: number | null;
  trailing_pe?: number | null;
  forward_pe?: number | null;
  trailing_eps?: number | null;
  forward_eps?: number | null;
  ebitda?: number | null;
  revenue?: number | null;
  profit_margin?: number | null;
  gross_margin?: number | null;
  operating_margin?: number | null;
  ebitda_margin?: number | null;
  beta?: number | null;
  dividend_yield?: number | null;
  fifty_two_week_high?: number | null;
  fifty_two_week_low?: number | null;
  target_mean_price?: number | null;
  recommendation_key?: string | null;
}

export interface SimilarTickersResponse {
  ticker: string;
  sector: string | null;
  industry: string | null;
  similar_tickers: SimilarTicker[];
  /** Number of items in this page */
  count: number;
  /** Total matches available across all pages */
  total_count?: number;
  /** Echoed pagination limit */
  limit?: number;
  /** Echoed pagination offset */
  offset?: number;
  /** Whether additional results are available after this page */
  has_more?: boolean;
  match_type: 'sector_and_industry' | 'sector_only' | 'industry_only' | 'mixed' | 'no_matches' | 'not_applicable' | 'no_data';
  message?: string;
  error?: string;
}
