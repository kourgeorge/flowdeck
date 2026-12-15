"""Valuation helpers: scoring. Re-exported by valuation_tools."""

from typing import Optional, Dict, Any, List


# Sector-specific divergence thresholds for method agreement scoring
SECTOR_DIVERGENCE_THRESHOLDS = {
    "Technology": {"high": 0.25, "medium": 0.40},  # Higher tolerance for tech
    "Communication Services": {"high": 0.25, "medium": 0.40},
    "Consumer Cyclical": {"high": 0.20, "medium": 0.35},
    "Consumer Defensive": {"high": 0.15, "medium": 0.25},
    "Healthcare": {"high": 0.20, "medium": 0.35},
    "Financial Services": {"high": 0.15, "medium": 0.25},
    "Financial": {"high": 0.15, "medium": 0.25},
    "Industrials": {"high": 0.18, "medium": 0.30},
    "Basic Materials": {"high": 0.25, "medium": 0.40},
    "Energy": {"high": 0.30, "medium": 0.50},  # Cyclical = high variance
    "Utilities": {"high": 0.10, "medium": 0.20},  # Low tolerance for utilities
    "Real Estate": {"high": 0.15, "medium": 0.25},
    # Default for unknown sectors
    "default": {"high": 0.20, "medium": 0.35},
}

def _calculate_score_components(
    current_discount_pct: float,
    method_dispersion: float,
    sensitivity_range_pct: float,
    data_quality_score: float,
    sector: Optional[str],
    peer_deviation: Optional[float] = None,
    method_count: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Calculate valuation score with explicit component breakdown for transparency.
    
    Args:
        current_discount_pct: Discount/premium to fair value
        method_dispersion: Coefficient of variation between methods
        sensitivity_range_pct: Fair value range from sensitivity analysis (%)
        data_quality_score: 0-1 score for data availability (1 = all actual, 0 = all fallback)
        sector: Company sector for context-aware thresholds
        peer_deviation: Standard deviations from peer average (optional)
        method_count: Number of methods that produced a base value. None keeps
            the old behaviour of trusting method_dispersion as given.

    Returns:
        Dict with component scores (0-2 each), total (1-5, rescaled from the 0-10 component sum), and explanation
    """
    # Get sector-specific thresholds
    thresholds = SECTOR_DIVERGENCE_THRESHOLDS.get(sector or "default", SECTOR_DIVERGENCE_THRESHOLDS["default"])
    
    # 1. Method Agreement (0-2): How well do valuation methods converge?
    if method_count is not None and method_count < 2:
        # With one method the dispersion is 0 by construction, not because
        # anything agreed; scoring it as convergence rewarded missing data.
        method_agreement = 0.0
        method_desc = "only one method, no cross-check"
    elif method_dispersion < thresholds["high"]:
        method_agreement = 2.0
        method_desc = "excellent convergence"
    elif method_dispersion < thresholds["medium"]:
        method_agreement = 1.0
        method_desc = "moderate divergence"
    else:
        method_agreement = 0.0
        method_desc = "significant divergence"
    
    # 2. Sensitivity Stability (0-2): How stable is valuation to assumption changes?
    if sensitivity_range_pct < 10:
        sensitivity_stability = 2.0
        sensitivity_desc = "low sensitivity"
    elif sensitivity_range_pct < 20:
        sensitivity_stability = 1.0
        sensitivity_desc = "moderate sensitivity"
    else:
        sensitivity_stability = 0.0
        sensitivity_desc = "high sensitivity"
    
    # 3. Data Quality (0-2): How much actual vs fallback data?
    if data_quality_score >= 0.9:
        data_quality = 2.0
        data_desc = "high-quality actual data"
    elif data_quality_score >= 0.7:
        data_quality = 1.0
        data_desc = "mix of actual and estimated data"
    else:
        data_quality = 0.0
        data_desc = "significant data gaps"
    
    # 4. Assumption Realism (0-2): Are assumptions appropriate for sector/stage?
    # Based on discount/premium magnitude - extreme values suggest unrealistic assumptions
    abs_discount = abs(current_discount_pct)
    if abs_discount < 30:
        assumption_realism = 2.0
        assumption_desc = "realistic assumptions"
    elif abs_discount < 50:
        assumption_realism = 1.0
        assumption_desc = "somewhat aggressive assumptions"
    else:
        assumption_realism = 0.0
        assumption_desc = "potentially unrealistic assumptions"
    
    # 5. Peer Consistency (0-2): How does valuation compare to peers?
    if peer_deviation is not None:
        if abs(peer_deviation) < 1.0:
            peer_consistency = 2.0
            peer_desc = "consistent with peers"
        elif abs(peer_deviation) < 2.0:
            peer_consistency = 1.0
            peer_desc = "moderate deviation from peers"
        else:
            peer_consistency = 0.0
            peer_desc = "significant outlier vs peers"
    else:
        # No peer data available - use neutral score
        peer_consistency = 1.0
        peer_desc = "peer data unavailable"
    
    # Sum the five 0-2 components (raw 0-10), then rescale to the 1-5 score scale.
    # Rescale mapping (paired halving): raw 1,2->1 3,4->2 5,6->3 7,8->4 9,10->5.
    total_raw = method_agreement + sensitivity_stability + data_quality + assumption_realism + peer_consistency
    total_score = max(1, min(5, (round(total_raw) + 1) // 2))
    
    # Build explanation
    explanation = (
        f"Method Agreement: {method_agreement}/2 ({method_desc}, {method_dispersion*100:.1f}% dispersion vs {thresholds['high']*100:.0f}% threshold for {sector or 'default'}). "
        f"Sensitivity: {sensitivity_stability}/2 ({sensitivity_desc}, ±{sensitivity_range_pct:.1f}%). "
        f"Data Quality: {data_quality}/2 ({data_desc}, {data_quality_score*100:.0f}% actual). "
        f"Assumptions: {assumption_realism}/2 ({assumption_desc}, {abs_discount:.1f}% from current). "
        f"Peer Consistency: {peer_consistency}/2 ({peer_desc})."
    )
    
    return {
        "method_agreement": method_agreement,
        "sensitivity_stability": sensitivity_stability,
        "data_quality": data_quality,
        "assumption_realism": assumption_realism,
        "peer_consistency": peer_consistency,
        "total_score": total_score,
        "explanation": explanation,
    }


def _calculate_probability_distribution(
    current_price: float,
    bear: float,
    base: float,
    bull: float,
    sensitivity_low: float,
    sensitivity_high: float,
) -> Dict[str, Any]:
    """
    Generate probability distribution from scenarios and sensitivity for institutional analysis.
    
    Assumes triangular distribution:
    - P10 = bear - sensitivity cushion
    - P25 = bear
    - P50 = base
    - P75 = bull
    - P90 = bull + sensitivity cushion
    
    Args:
        current_price: Current market price
        bear: Bear case fair value
        base: Base case fair value
        bull: Bull case fair value
        sensitivity_low: Lowest fair value from sensitivity analysis
        sensitivity_high: Highest fair value from sensitivity analysis
    
    Returns:
        Dict with P10/P25/P50/P75/P90, expected value, risk/reward metrics
    """
    # Calculate percentiles using triangular distribution
    p10 = min(bear, sensitivity_low)
    p25 = bear
    p50 = base
    p75 = bull
    p90 = max(bull, sensitivity_high)
    
    # Calculate probability-weighted expected value
    # Using triangular distribution weights: P10(10%), P25(15%), P50(50%), P75(15%), P90(10%)
    expected_value = (0.10 * p10 + 0.15 * p25 + 0.50 * p50 + 0.15 * p75 + 0.10 * p90)
    
    # Calculate risk/reward metrics
    downside_risk_pct = ((current_price - p10) / current_price * 100) if current_price > 0 else 0
    upside_potential_pct = ((p90 - current_price) / current_price * 100) if current_price > 0 else 0
    # At or below P10 there is no modelled downside, so upside/downside has
    # no meaning. It used to come out as 0, which reads as "terrible
    # risk/reward" for the best case; leave it None and flag why instead.
    no_downside_to_p10 = downside_risk_pct <= 0
    risk_reward_ratio = None if no_downside_to_p10 else upside_potential_pct / downside_risk_pct

    result = {
        "p10": p10,
        "p25": p25,
        "p50": p50,
        "p75": p75,
        "p90": p90,
        "expected_value": expected_value,
        "downside_risk_pct": downside_risk_pct,
        "upside_potential_pct": upside_potential_pct,
        "risk_reward_ratio": risk_reward_ratio,
    }
    if no_downside_to_p10:
        result["no_downside_to_p10"] = True
    return result


def _interpret_scenarios(
    current_price: float,
    bear: float,
    base: float,
    bull: float,
    implied_growth: Optional[float],
    base_growth: float,
) -> Dict[str, Any]:
    """
    Interpret bull/bear scenarios with market-implied expectations.
    
    Determines:
    - Which scenario market is pricing (closest to current price)
    - Probability-weighted expected return
    - Asymmetry (upside vs downside)
    - Downside protection
    
    Args:
        current_price: Current market price
        bear: Bear case fair value
        base: Base case fair value
        bull: Bull case fair value
        implied_growth: Market-implied growth rate from reverse DCF
        base_growth: Base case growth assumption
    
    Returns:
        Dict with scenario interpretation and investment implications
    """
    # Determine which scenario market is pricing
    distances = {
        "bear": abs(current_price - bear),
        "base": abs(current_price - base),
        "bull": abs(current_price - bull),
    }
    market_implied_scenario = min(distances.keys(), key=lambda k: distances[k])
    
    # Calculate implied probability (inverse distance weighting)
    total_distance = sum(distances.values())
    if total_distance > 0:
        market_implied_probability_pct = (1 - distances[market_implied_scenario] / total_distance) * 100
    else:
        market_implied_probability_pct = 33.3
    
    # Calculate expected return using scenario probabilities (25/50/25)
    expected_return_pct = (
        0.25 * ((bear - current_price) / current_price * 100) +
        0.50 * ((base - current_price) / current_price * 100) +
        0.25 * ((bull - current_price) / current_price * 100)
    ) if current_price > 0 else 0
    
    # Calculate downside protection and upside capture
    downside_protection_pct = ((current_price - bear) / current_price * 100) if current_price > 0 else 0
    upside_capture_pct = ((bull - current_price) / current_price * 100) if current_price > 0 else 0
    
    # Calculate asymmetry ratio
    # At or below the bear value there is no modelled downside. Exactly at
    # bear used to give 0 ("Unfavorable") and below bear used abs() to give a
    # large "Favorable" ratio, both from a division with no real meaning.
    # Leave the ratio None and say plainly what the numbers show.
    no_downside_to_bear = downside_protection_pct <= 0
    asymmetry_ratio = None if no_downside_to_bear else upside_capture_pct / downside_protection_pct

    # Build interpretation
    if market_implied_scenario == "bear":
        scenario_desc = "Market is pricing in the bear case, suggesting pessimism or risk aversion"
    elif market_implied_scenario == "bull":
        scenario_desc = "Market is pricing in the bull case, suggesting optimism or high growth expectations"
    else:
        scenario_desc = "Market is pricing close to base case, suggesting balanced expectations"
    
    if implied_growth is not None and base_growth is not None:
        growth_comparison = implied_growth - base_growth
        if abs(growth_comparison) < 0.02:  # Within 2%
            growth_desc = f"Market-implied growth ({implied_growth*100:.1f}%) aligns with base case assumptions"
        elif growth_comparison > 0:
            growth_desc = f"Market expects higher growth ({implied_growth*100:.1f}%) than base case ({base_growth*100:.1f}%)"
        else:
            growth_desc = f"Market is more conservative ({implied_growth*100:.1f}%) than base case ({base_growth*100:.1f}%)"
    else:
        growth_desc = "Market-implied growth not available"
    
    # Risk/reward assessment
    if no_downside_to_bear:
        risk_reward_desc = (
            f"Price is at or below the bear case: no modelled downside; "
            f"upside to bull {upside_capture_pct:.1f}%"
        )
    elif asymmetry_ratio > 2.0:
        risk_reward_desc = "Favorable risk/reward with significant upside potential"
    elif asymmetry_ratio > 1.0:
        risk_reward_desc = "Positive risk/reward with moderate upside"
    elif asymmetry_ratio > 0.5:
        risk_reward_desc = "Balanced risk/reward profile"
    else:
        risk_reward_desc = "Unfavorable risk/reward with limited upside"
    
    interpretation = f"{scenario_desc}. {growth_desc}. {risk_reward_desc}."
    
    result = {
        "market_implied_scenario": market_implied_scenario,
        "market_implied_probability_pct": market_implied_probability_pct,
        "expected_return_pct": expected_return_pct,
        "downside_protection_pct": downside_protection_pct,
        "upside_capture_pct": upside_capture_pct,
        "asymmetry_ratio": asymmetry_ratio,
        "interpretation": interpretation,
    }
    if no_downside_to_bear:
        result["no_downside_to_bear"] = True
    return result


# The one place the valuation score bands live. The valuation prompt and the
# valuation_score schema description are built from these (T-428): they used to
# carry their own hand-written ±5% / 5-25% bands, so the model scored a stock
# 7% below fair value as 4 while this function said 3, and the saved score
# flipped between runs. Each row is (lowest current_discount_pct, score, label),
# checked top-down; anything below the last row scores 1.
VALUATION_SCORE_BANDS = (
    (25.0, 5, "Significantly undervalued"),
    (10.0, 4, "Undervalued"),
    (-10.0, 3, "Fairly valued"),
    (-20.0, 2, "Moderately overvalued"),
)
VALUATION_SCORE_FLOOR = (1, "Significantly overvalued")


def _pct(value: float) -> str:
    return f"{value:g}%"


def valuation_score_band_lines() -> List[str]:
    """One line per score (5 down to 1), in current_discount_pct terms, plus the conviction rule."""
    lines = []
    upper = None
    for lower, score, label in VALUATION_SCORE_BANDS:
        if upper is None:
            rng = f"current_discount_pct >= {_pct(lower)}"
        else:
            rng = f"{_pct(lower)} <= current_discount_pct < {_pct(upper)}"
        lines.append(f"{score}: {label} ({rng})")
        upper = lower
    floor_score, floor_label = VALUATION_SCORE_FLOOR
    lines.append(f"{floor_score}: {floor_label} (current_discount_pct < {_pct(upper)})")
    lines.append(VALUATION_SCORE_CONVICTION_RULE)
    return lines


# Kept in words next to the code below that applies it, so the text the model
# reads matches what _deterministic_score does.
VALUATION_SCORE_CONVICTION_RULE = (
    "Then adjust for conviction: low conviction lowers the score by 1 (never below 1); "
    "high conviction raises a score of 4 or more by 1 (never above 5); medium leaves it unchanged."
)


def _deterministic_score(current_discount_pct: float, conviction: str = "medium") -> int:
    """
    Calculate valuation score based on discount/premium and conviction level.

    Args:
        current_discount_pct: Percentage discount (positive) or premium (negative)
            Formula: ((fair_value - current_price) / fair_value) × 100
            - Positive value: Trading BELOW fair value (discount/undervalued) = Good opportunity
            - Negative value: Trading ABOVE fair value (premium/overvalued) = Caution
        conviction: Conviction level ("high", "medium", "low")

    Returns:
        Score from 1-5 per VALUATION_SCORE_BANDS, then the conviction adjustment.
    """
    base = VALUATION_SCORE_FLOOR[0]
    for lower, score, _label in VALUATION_SCORE_BANDS:
        if current_discount_pct >= lower:
            base = score
            break

    # Adjust for conviction level
    if conviction == "low":
        # Reduce score for low conviction (more uncertainty)
        base = max(base - 1, 1)
    elif conviction == "high" and base >= 4:
        # Boost high conviction opportunities (but not overvalued stocks)
        base = min(base + 1, 5)

    return base


def _determine_dynamic_method_weights(
    *,
    sector: Optional[str],
    is_high_growth: bool,
    current_fcf: float,
    current_fcf_for_valuation: float,
    fcf_normalization_note: Optional[Dict[str, Any]],
    growth_samples: List[float],
    growth_data_source: List[str],
    eps: Optional[float],
    trailing_pe: Optional[float],
    forward_pe: Optional[float],
    ebitda: Optional[float],
    total_debt: float,
    market_cap: float,
    revenue_ttm: float,
    fcf_estimated: bool = False,
    dcf_available: bool = True,
) -> Dict[str, float]:
    scores = {
        "DCF": 1.0,
        "P/E Comps": 1.0,
        "EV/EBITDA": 1.0,
    }

    debt_ratio = total_debt / max(total_debt + market_cap, 1.0)
    fcf_margin = current_fcf / revenue_ttm if revenue_ttm > 0 else 0.0
    normalized_fcf_ratio = (
        current_fcf_for_valuation / max(abs(current_fcf), 1.0)
        if current_fcf < 0 else 1.0
    )
    sector_normalized = (sector or "").strip().lower()

    if current_fcf <= 0:
        scores["DCF"] *= 0.45
    elif fcf_margin < 0.05:
        scores["DCF"] *= 0.80
    else:
        scores["DCF"] *= 1.15

    if fcf_normalization_note:
        scores["DCF"] *= 0.75 if is_high_growth else 0.60
        if normalized_fcf_ratio > 2.0:
            scores["DCF"] *= 0.85

    if fcf_estimated:
        # FCF came from RevenueTTM x ProfitMargin, not a cash-flow statement.
        scores["DCF"] *= 0.60

    if "FALLBACK_ESTIMATE" in growth_data_source:
        scores["DCF"] *= 0.75
    elif len(growth_samples) >= 3:
        scores["DCF"] *= 1.10
    elif len(growth_samples) == 1:
        scores["DCF"] *= 0.90

    if is_high_growth:
        scores["DCF"] *= 0.90
        scores["P/E Comps"] *= 0.85
        scores["EV/EBITDA"] *= 1.10

    pe_available = (eps is not None and eps > 0) or (forward_pe is not None and forward_pe > 0)
    if eps is None or eps <= 0:
        scores["P/E Comps"] = 0.05
    else:
        if trailing_pe is None and forward_pe is None:
            scores["P/E Comps"] *= 0.85
        if forward_pe is not None and forward_pe > 60:
            scores["P/E Comps"] *= 0.75
        elif forward_pe is not None and forward_pe < 8:
            scores["P/E Comps"] *= 0.90

    ebitda_available = ebitda is not None and ebitda > 0
    if ebitda_available:
        scores["EV/EBITDA"] *= 1.10

    if debt_ratio > 0.25:
        scores["EV/EBITDA"] *= 1.20
        scores["P/E Comps"] *= 0.90
    elif debt_ratio < 0.10:
        scores["DCF"] *= 1.05

    if revenue_ttm > 0 and (abs(current_fcf_for_valuation) / revenue_ttm) < 0.03:
        scores["EV/EBITDA"] *= 1.10

    if any(keyword in sector_normalized for keyword in ("financial", "bank", "insurance", "capital markets")):
        scores["DCF"] *= 0.55
        scores["P/E Comps"] *= 1.15
        scores["EV/EBITDA"] *= 0.75
    elif "real estate" in sector_normalized or "reit" in sector_normalized:
        scores["DCF"] *= 0.80
        scores["EV/EBITDA"] *= 1.20
    elif "utilities" in sector_normalized:
        scores["DCF"] *= 1.15
        scores["EV/EBITDA"] *= 1.10
    elif any(keyword in sector_normalized for keyword in ("technology", "software", "internet")):
        scores["DCF"] *= 1.05 if current_fcf_for_valuation > 0 else 0.85
        scores["P/E Comps"] *= 0.90
        scores["EV/EBITDA"] *= 1.10
    elif any(keyword in sector_normalized for keyword in ("energy", "materials", "industrials", "manufacturing")):
        scores["EV/EBITDA"] *= 1.15

    scores = {method: max(score, 0.05) for method, score in scores.items()}
    if not ebitda_available:
        # Without real EBITDA the EV/EBITDA value is made up, so it gets no
        # weight at all (it used to be defaulted to $1 and then boosted).
        scores["EV/EBITDA"] = 0.0
    if not pe_available:
        # No positive EPS and no forward P/E: the P/E value would be built on a
        # made-up $0.01 EPS (a $40 loss-maker came out at $0.22), so drop it.
        scores["P/E Comps"] = 0.0
    if not dcf_available:
        # Projected cash flows do not cover net debt, so the DCF only shows
        # its $1.00 floor. Blending that at normal weight dragged a $43.20
        # P/E value down to $36.42 (T-209), so drop it like the comps above.
        scores["DCF"] = 0.0
    total_score = sum(scores.values()) or 1.0
    normalized = {method: score / total_score for method, score in scores.items()}

    return normalized
