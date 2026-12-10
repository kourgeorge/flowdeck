"""
Valuation Analyst - Multi-method fair value analysis with scenario modeling.
"""

import logging
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from ..utils.agent_utils import (
    get_events,
    get_ticker_quote,
    get_fundamentals,
    get_balance_sheet,
    get_cashflow,
    get_income_statement,
)
from ..utils.valuation_tools import (
    calculate_multi_method_valuation,
    calculate_valuation_summary_table,
    get_peer_comparables,
    get_growth_estimates,
    get_wacc_inputs,
    get_dcf_inputs,
)
from ..utils.market_rates_tools import get_market_rates
from .self_contained_analyst import create_self_contained_analyst
from .output_schema import analyst_key_takeaways_field
from .prompts import build_valuation_analyst_prompt

logger = logging.getLogger(__name__)


class ValuationScoreBreakdown(BaseModel):
    """Explicit breakdown of valuation score components."""
    method_agreement: float = Field(ge=0, le=2, description="Score for method convergence (0-2)")
    sensitivity_stability: float = Field(ge=0, le=2, description="Score for low sensitivity to assumptions (0-2)")
    data_quality: float = Field(ge=0, le=2, description="Score for data availability and quality (0-2)")
    assumption_realism: float = Field(ge=0, le=2, description="Score for sector-appropriate assumptions (0-2)")
    peer_consistency: float = Field(ge=0, le=2, description="Score for consistency with peer valuations (0-2)")
    total_score: int = Field(ge=1, le=5, description="Final valuation score on the 1-5 scale (five 0-2 components summed to 0-10, then rescaled to 1-5)")
    explanation: str = Field(description="Detailed explanation of score components")


_LEFT_OUT_NOTE = (
    " Use null (not 0) when calculate_multi_method_valuation returned null for this "
    "method, e.g. EV/EBITDA when the company reports no usable EBITDA."
)


class ValuationMethodScenario(BaseModel):
    # Values are nullable but still required: since T-58 the tool leaves EV/EBITDA
    # out (null, 0% weight) when EBITDA is missing, and a float-only schema pushed
    # the model to write 0 -- a $0 fair value that looks like a real result.
    bear: Optional[float] = Field(description="Bear-case fair value per share for this method." + _LEFT_OUT_NOTE)
    base: Optional[float] = Field(description="Base-case fair value per share for this method." + _LEFT_OUT_NOTE)
    bull: Optional[float] = Field(description="Bull-case fair value per share for this method." + _LEFT_OUT_NOTE)


class ValuationProbabilityDistribution(BaseModel):
    """Probability-weighted return distribution for institutional analysis."""
    p10: float = Field(description="10th percentile outcome (pessimistic)")
    p25: float = Field(description="25th percentile (bear case)")
    p50: float = Field(description="50th percentile (median/base case)")
    p75: float = Field(description="75th percentile (bull case)")
    p90: float = Field(description="90th percentile (optimistic)")
    expected_value: float = Field(description="Probability-weighted expected value")
    downside_risk_pct: float = Field(description="Distance from current to P10 (%)")
    upside_potential_pct: float = Field(description="Distance from current to P90 (%)")
    risk_reward_ratio: Optional[float] = Field(
        default=None,
        description="Upside/Downside ratio. Null when the price is at or below P10 (no modelled downside); copy null, never write 0.",
    )
    no_downside_to_p10: Optional[bool] = Field(
        default=None, description="True when the price is at or below P10, so there is no modelled downside."
    )


class ScenarioInterpretation(BaseModel):
    """Bull vs bear scenario interpretation with market expectations."""
    market_implied_scenario: str = Field(description="Which scenario (bear/base/bull) is market pricing")
    market_implied_probability_pct: float = Field(description="Implied probability of that scenario (%)")
    expected_return_pct: float = Field(description="Probability-weighted expected return (%)")
    downside_protection_pct: float = Field(description="Cushion to bear case (%)")
    upside_capture_pct: float = Field(description="Potential to bull case (%)")
    asymmetry_ratio: Optional[float] = Field(
        default=None,
        description="Upside/downside ratio. Null when the price is at or below the bear case (no modelled downside); copy null, never write 0.",
    )
    no_downside_to_bear: Optional[bool] = Field(
        default=None, description="True when the price is at or below the bear case, so there is no modelled downside."
    )
    interpretation: str = Field(description="What this means for investors")


# Since T-231 a single scenario can be null: a bear (or bull) DCF / EV/EBITDA
# that does not cover net debt is left out instead of showing its $1.00 /
# $0.01 floor, and a scenario fair value with any such gap is n/a. A
# float-only schema would fail the structured step or push the model to
# invent the missing number.
_NULL_SCENARIO_NOTE = " Copy null from the tool when it returned null; never write 0."


class ValuationSummaryRow(BaseModel):
    method: str = Field(description="Valuation method name")
    bear: Optional[float] = Field(description="Bear-case valuation for this method." + _NULL_SCENARIO_NOTE)
    base: Optional[float] = Field(description="Base-case valuation for this method." + _NULL_SCENARIO_NOTE)
    bull: Optional[float] = Field(description="Bull-case valuation for this method." + _NULL_SCENARIO_NOTE)
    weight: float = Field(description="Method weight as a decimal")
    implied_value: Optional[float] = Field(description="Scenario-weighted implied value for this method." + _NULL_SCENARIO_NOTE)


class ValuationSummaryWeightedAverage(BaseModel):
    bear: Optional[float] = Field(description="Weighted average bear-case valuation." + _NULL_SCENARIO_NOTE)
    base: Optional[float] = Field(description="Weighted average base-case valuation." + _NULL_SCENARIO_NOTE)
    bull: Optional[float] = Field(description="Weighted average bull-case valuation." + _NULL_SCENARIO_NOTE)
    weight: float = Field(description="Total weight, expected to equal 1.0")
    implied_value: Optional[float] = Field(description="Weighted average implied valuation." + _NULL_SCENARIO_NOTE)


class ValuationSummaryTable(BaseModel):
    rows: List[ValuationSummaryRow] = Field(description="Per-method valuation rows")
    weighted_avg: ValuationSummaryWeightedAverage = Field(
        description="Weighted-average valuation summary row"
    )


class ValuationBridge(BaseModel):
    current_price: float = Field(description="Current share price used in the bridge")
    growth_premium: float = Field(description="Bridge component attributed to growth")
    multiple_expansion: float = Field(description="Bridge component attributed to multiple expansion")
    risk_discount: float = Field(description="Bridge component attributed to risk discount")
    fair_value: float = Field(description="Bridge ending fair value")


class ValuationSensitivityRange(BaseModel):
    parameter_name: str = Field(description="Name of the parameter being varied")
    base_value: float = Field(description="Base case value of the parameter")
    delta_absolute: float = Field(description="Absolute change applied (±)")
    delta_percent: float = Field(description="Percentage change applied (±%)")
    low_value: float = Field(description="Lower bound parameter value")
    high_value: float = Field(description="Upper bound parameter value")
    fair_value_low: float = Field(description="Fair value at low parameter value")
    fair_value_high: float = Field(description="Fair value at high parameter value")
    fair_value_range_pct: float = Field(description="Fair value range as % of base")


class ValuationSensitivity(BaseModel):
    fcf_growth_rate: Optional[ValuationSensitivityRange] = None
    wacc: Optional[ValuationSensitivityRange] = None
    terminal_growth: Optional[ValuationSensitivityRange] = None
    exit_multiple: Optional[ValuationSensitivityRange] = None


class ValuationAnalysisOutput(BaseModel):
    """Structured output for valuation analysis including fair values and conviction."""
    
    report: str = Field(
        description="Comprehensive valuation analysis report covering multiple methods, scenarios, and sensitivity analysis"
    )
    valuation_score: int = Field(
        ge=1, le=5,
        description=(
            "Valuation score from 1-5 based on upside/downside to fair value. "
            "1: Significantly overvalued (>20% downside), "
            "2: Moderately overvalued (5-20% downside), "
            "3: Fairly valued (±5%), "
            "4: Undervalued (5-25% upside), "
            "5: Significantly undervalued (>25% upside)"
        )
    )
    valuation_score_breakdown: ValuationScoreBreakdown = Field(
        description="Explicit breakdown of valuation score components for transparency"
    )
    fair_value_bear: Optional[float] = Field(
        description="Conservative fair value estimate (bear case scenario)." + _NULL_SCENARIO_NOTE
    )
    fair_value_base: float = Field(
        description="Base case fair value estimate (most likely scenario)"
    )
    fair_value_bull: Optional[float] = Field(
        description="Optimistic fair value estimate (bull case scenario)." + _NULL_SCENARIO_NOTE
    )
    current_discount_pct: float = Field(
        description=(
            "Percentage discount/premium of current price vs base fair value. "
            "Positive = trading below fair value (discount), "
            "Negative = trading above fair value (premium)"
        )
    )
    valuation_conviction: Literal["high", "medium", "low"] = Field(
        description=(
            "Conviction level in the valuation. "
            "high: Multiple methods converge, clear drivers, low sensitivity. "
            "medium: Some method divergence, moderate uncertainty. "
            "low: Wide dispersion, high sensitivity, unclear drivers"
        )
    )
    valuation_key_assumptions: List[str] = Field(
        default_factory=list,
        max_length=5,
        description="Top 3-5 most critical assumptions driving the valuation (e.g., 'FCF growth 15%', 'WACC 9.5%')"
    )
    dcf: ValuationMethodScenario = Field(
        description="DCF fair value outputs by scenario"
    )
    pe_comps: ValuationMethodScenario = Field(
        description="P/E comps fair value outputs by scenario"
    )
    ev_ebitda: ValuationMethodScenario = Field(
        description=(
            "EV/EBITDA fair value outputs by scenario. All three values must be null "
            "(never 0) when the tool left EV/EBITDA out"
        )
    )
    valuation_summary: ValuationSummaryTable = Field(
        description="Deterministic valuation summary generated from calculate_valuation_summary_table"
    )
    valuation_bridge: ValuationBridge = Field(
        description="Deterministic bridge from current price to fair value"
    )
    valuation_sensitivity: ValuationSensitivity = Field(
        description="Deterministic sensitivity analysis ranges"
    )
    probability_distribution: Optional[ValuationProbabilityDistribution] = Field(
        description=(
            "Probability-weighted return distribution (P10/P50/P90) for institutional analysis. "
            "Write null when the tool returned it empty (a bear or bull fair value is n/a); "
            "never fill in numbers"
        )
    )
    scenario_interpretation: Optional[ScenarioInterpretation] = Field(
        description=(
            "Bull vs bear scenario interpretation with market-implied expectations. "
            "Write null when the tool returned it empty (a bear or bull fair value is n/a); "
            "never fill in numbers"
        )
    )
    key_takeaways: List[str] = analyst_key_takeaways_field()


def create_valuation_analyst(llm):
    """Create a self-contained valuation analyst that handles all tool calling internally."""
    return create_self_contained_analyst(
        llm=llm,
        tools=[
            get_events,
            get_ticker_quote,
            get_fundamentals,
            get_peer_comparables,
            get_growth_estimates,
            get_wacc_inputs,
            get_dcf_inputs,
            get_market_rates,
            calculate_multi_method_valuation,
            get_balance_sheet,
            get_cashflow,
            get_income_statement,
            # calculate_valuation_summary_table removed - redundant with calculate_multi_method_valuation
        ],
        prompt_builder=build_valuation_analyst_prompt,
        structured_output_class=ValuationAnalysisOutput,
        score_field="valuation_score",
        report_field="valuation_report",
        agent_name="Valuation Analyst",
        max_iterations=5,  # Increased from 4: allows buffer if LLM doesn't batch tools optimally
    )

# Made with Bob
