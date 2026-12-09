"""Valuation helpers: bridge. Re-exported by valuation_tools."""

from typing import Optional, Dict, Any
from statistics import pstdev
from .statements import (
    _discounted_cash_flow_value,
)
from .common import (
    DEFAULT_METHOD_WEIGHTS,
    _weighted_base_value,
)


def _build_valuation_bridge(
    current_price: float,
    fair_value_base: float,
    dcf_base: Optional[float],
    pe_comps_base: Optional[float],
    ev_ebitda_base: Optional[float],
    method_weights: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    """
    Build valuation bridge attributing price gap to growth, multiples, and risk.
    
    Attribution logic:
    - Growth premium: DCF value above current price (future cash flow value)
    - Multiple expansion: Comps value above current price (peer re-rating potential)
    - Risk discount: Difference between methods (uncertainty/risk premium)
    """
    method_weights = method_weights or DEFAULT_METHOD_WEIGHTS
    # Left-out comps methods carry None; average only the ones that exist, and
    # with neither the comps side simply adds no upside.
    comps_values = [v for v in (pe_comps_base, ev_ebitda_base) if v is not None]
    avg_comps_base = sum(comps_values) / len(comps_values) if comps_values else 0.0
    total_gap = fair_value_base - current_price

    # Handle overvalued case (negative gap)
    if total_gap <= 0:
        return {
            "current_price": current_price,
            "growth_premium": 0.0,
            "multiple_expansion": 0.0,
            "risk_discount": abs(total_gap),  # Premium being paid
            "fair_value": fair_value_base,
        }

    # Calculate actual contributions from each method. A left-out DCF (None,
    # no positive equity value) adds no growth premium.
    dcf_contribution = max(dcf_base - current_price, 0.0) if dcf_base is not None else 0.0
    comps_contribution = max(avg_comps_base - current_price, 0.0)
    
    # Determine which driver is dominant
    if dcf_base is not None and dcf_base > avg_comps_base:
        # DCF-driven: Growth is the primary driver
        # Growth premium = DCF upside
        growth_premium = dcf_contribution
        
        # Multiple expansion = additional comps upside
        multiple_expansion = comps_contribution
        
        # Risk discount = difference between weighted fair value and sum of components
        # This captures the discount applied when averaging methods
        implied_total = growth_premium + multiple_expansion
        risk_discount = max(implied_total - total_gap, 0.0)
        
    else:
        # Comps-driven: Multiple expansion is the primary driver
        # Multiple expansion = comps upside
        multiple_expansion = comps_contribution
        
        # Growth premium = additional DCF upside
        growth_premium = dcf_contribution
        
        # Risk discount = difference between weighted fair value and sum of components
        implied_total = growth_premium + multiple_expansion
        risk_discount = max(implied_total - total_gap, 0.0)
    
    # Handle edge case where components don't sum to gap
    # This happens when fair value is between current price and both methods
    if growth_premium + multiple_expansion < total_gap:
        # Distribute shortfall proportionally to method distances from current price
        shortfall = total_gap - (growth_premium + multiple_expansion)
        
        total_distance = dcf_contribution + comps_contribution
        if total_distance > 0:
            # Proportional allocation based on method contributions
            growth_weight = dcf_contribution / total_distance
            multiple_weight = comps_contribution / total_distance
            
            growth_premium += shortfall * growth_weight
            multiple_expansion += shortfall * multiple_weight
        else:
            # Equal split if no clear driver
            growth_premium += shortfall * 0.5
            multiple_expansion += shortfall * 0.5

    return {
        "current_price": current_price,
        "growth_premium": round(growth_premium, 2),
        "multiple_expansion": round(multiple_expansion, 2),
        "risk_discount": round(risk_discount, 2),
        "fair_value": fair_value_base,
    }


def _build_sensitivity_analysis(
    *,
    current_fcf: float,
    base_growth: float,
    wacc_base: float,
    terminal_growth_base: float,
    net_debt: float,
    shares_outstanding: float,
    pe_comps_base: Optional[float],
    ev_ebitda_base: Optional[float],
    dcf_base: Optional[float],
    base_ev_multiple: float,
    ebitda: Optional[float],
    beta: float = 1.0,
    growth_samples: Optional[list] = None,
    method_weights: Optional[Dict[str, float]] = None,
    ev_multiple_defaulted: bool = False,
) -> Dict[str, Optional[Dict[str, Any]]]:
    """
    Build sensitivity analysis with dynamic deltas based on actual uncertainty.
    
    Args:
        beta: Company beta for WACC uncertainty calculation
        growth_samples: List of growth rate samples for volatility calculation
    """
    method_weights = method_weights or DEFAULT_METHOD_WEIGHTS
    # DCF left out (no positive equity value, T-209): its weight is 0, so the
    # FCF growth / WACC / terminal growth rows cannot move fair value. Leave
    # them out like the exit-multiple row rather than show flat ranges.
    dcf_included = dcf_base is not None
    dcf_for_blend = dcf_base if dcf_included else 0.0

    def weighted_from_dcf(dcf_value: float) -> float:
        return _weighted_base_value(dcf_value, pe_comps_base, ev_ebitda_base, method_weights)

    # Calculate dynamic growth delta based on historical volatility
    if growth_samples and len(growth_samples) >= 2:
        growth_std = pstdev(growth_samples)
        # Use 1 standard deviation for sensitivity (captures ~68% of outcomes)
        growth_delta = min(max(growth_std, 0.01), 0.05)  # Between 1% and 5%
    else:
        growth_delta = 0.02  # Fallback to 2%
    
    # Calculate dynamic WACC delta based on beta uncertainty
    # Higher beta = more systematic risk = more WACC uncertainty
    wacc_uncertainty = 0.005 + (0.005 * abs(beta - 1.0))  # 0.5% base + beta adjustment
    wacc_delta = min(wacc_uncertainty, 0.02)  # Cap at 2%
    
    # Terminal growth delta: smaller than FCF growth (more stable long-term)
    terminal_delta = 0.005  # 0.5% is reasonable for perpetual growth
    
    # Exit multiple delta: scale with current multiple (higher multiples = more volatility)
    exit_multiple_delta = max(base_ev_multiple * 0.15, 2.0)  # 15% of current or min 2x

    # Calculate sensitivity ranges
    fcf_low = _discounted_cash_flow_value(
        current_fcf=current_fcf,
        growth=base_growth - growth_delta,
        wacc=wacc_base,
        terminal_growth=terminal_growth_base,
        net_debt=net_debt,
        shares_outstanding=shares_outstanding,
    )
    fcf_high = _discounted_cash_flow_value(
        current_fcf=current_fcf,
        growth=base_growth + growth_delta,
        wacc=wacc_base,
        terminal_growth=terminal_growth_base,
        net_debt=net_debt,
        shares_outstanding=shares_outstanding,
    )
    wacc_low = _discounted_cash_flow_value(
        current_fcf=current_fcf,
        growth=base_growth,
        wacc=wacc_base - wacc_delta,
        terminal_growth=terminal_growth_base,
        net_debt=net_debt,
        shares_outstanding=shares_outstanding,
    )
    wacc_high = _discounted_cash_flow_value(
        current_fcf=current_fcf,
        growth=base_growth,
        wacc=wacc_base + wacc_delta,
        terminal_growth=terminal_growth_base,
        net_debt=net_debt,
        shares_outstanding=shares_outstanding,
    )
    tg_low = _discounted_cash_flow_value(
        current_fcf=current_fcf,
        growth=base_growth,
        wacc=wacc_base,
        terminal_growth=terminal_growth_base - terminal_delta,
        net_debt=net_debt,
        shares_outstanding=shares_outstanding,
    )
    tg_high = _discounted_cash_flow_value(
        current_fcf=current_fcf,
        growth=base_growth,
        wacc=wacc_base,
        terminal_growth=terminal_growth_base + terminal_delta,
        net_debt=net_debt,
        shares_outstanding=shares_outstanding,
    )
    # No real EBITDA means EV/EBITDA is out of the blend (weight 0%), so the
    # exit multiple cannot move fair value. Reporting a row anyway showed the
    # default 14x with a flat "$50.11 to $50.11" range, which the analyst was
    # told to quote verbatim; leave the row out instead.
    exit_multiple_included = ebitda is not None and ebitda > 0 and ev_ebitda_base is not None
    if exit_multiple_included:
        exit_low_ev = max((((ebitda * (base_ev_multiple - exit_multiple_delta)) - net_debt) / shares_outstanding), 0.01)
        exit_high_ev = max((((ebitda * (base_ev_multiple + exit_multiple_delta)) - net_debt) / shares_outstanding), 0.01)
        exit_fv_low = _weighted_base_value(dcf_for_blend, pe_comps_base, exit_low_ev, method_weights)
        exit_fv_high = _weighted_base_value(dcf_for_blend, pe_comps_base, exit_high_ev, method_weights)

    # Calculate fair value ranges
    fcf_fv_low = min(weighted_from_dcf(fcf_low), weighted_from_dcf(fcf_high))
    fcf_fv_high = max(weighted_from_dcf(fcf_low), weighted_from_dcf(fcf_high))
    wacc_fv_low = min(weighted_from_dcf(wacc_high), weighted_from_dcf(wacc_low))
    wacc_fv_high = max(weighted_from_dcf(wacc_high), weighted_from_dcf(wacc_low))
    tg_fv_low = min(weighted_from_dcf(tg_low), weighted_from_dcf(tg_high))
    tg_fv_high = max(weighted_from_dcf(tg_low), weighted_from_dcf(tg_high))

    # Calculate base fair value for percentage calculations
    base_fv = _weighted_base_value(dcf_for_blend, pe_comps_base, ev_ebitda_base, method_weights)
    
    return {
        "fcf_growth_rate": None if not dcf_included else {
            "parameter_name": "FCF Growth Rate",
            "base_value": round(base_growth, 4),
            "delta_absolute": round(growth_delta, 4),
            "delta_percent": round((growth_delta / base_growth * 100) if base_growth != 0 else 0, 2),
            "low_value": round(base_growth - growth_delta, 4),
            "high_value": round(base_growth + growth_delta, 4),
            "fair_value_low": round(fcf_fv_low, 2),
            "fair_value_high": round(fcf_fv_high, 2),
            "fair_value_range_pct": round(((fcf_fv_high - fcf_fv_low) / base_fv * 100) if base_fv > 0 else 0, 2),
        },
        "wacc": None if not dcf_included else {
            "parameter_name": "WACC",
            "base_value": round(wacc_base, 4),
            "delta_absolute": round(wacc_delta, 4),
            "delta_percent": round((wacc_delta / wacc_base * 100) if wacc_base != 0 else 0, 2),
            "low_value": round(wacc_base - wacc_delta, 4),
            "high_value": round(wacc_base + wacc_delta, 4),
            "fair_value_low": round(wacc_fv_low, 2),
            "fair_value_high": round(wacc_fv_high, 2),
            "fair_value_range_pct": round(((wacc_fv_high - wacc_fv_low) / base_fv * 100) if base_fv > 0 else 0, 2),
        },
        "terminal_growth": None if not dcf_included else {
            "parameter_name": "Terminal Growth Rate",
            "base_value": round(terminal_growth_base, 4),
            "delta_absolute": round(terminal_delta, 4),
            "delta_percent": round((terminal_delta / terminal_growth_base * 100) if terminal_growth_base != 0 else 0, 2),
            "low_value": round(terminal_growth_base - terminal_delta, 4),
            "high_value": round(terminal_growth_base + terminal_delta, 4),
            "fair_value_low": round(tg_fv_low, 2),
            "fair_value_high": round(tg_fv_high, 2),
            "fair_value_range_pct": round(((tg_fv_high - tg_fv_low) / base_fv * 100) if base_fv > 0 else 0, 2),
        },
        "exit_multiple": {
            # Same flag as the key assumption: no EVToEBITDA / EnterpriseValue
            # was reported, so the base is our 14x guess, not a market value.
            "parameter_name": (
                "Exit EV/EBITDA Multiple (default 14.0x assumption)"
                if ev_multiple_defaulted
                else "Exit EV/EBITDA Multiple"
            ),
            "base_value": round(base_ev_multiple, 2),
            "delta_absolute": round(exit_multiple_delta, 2),
            "delta_percent": round((exit_multiple_delta / base_ev_multiple * 100) if base_ev_multiple != 0 else 0, 2),
            "low_value": round(base_ev_multiple - exit_multiple_delta, 2),
            "high_value": round(base_ev_multiple + exit_multiple_delta, 2),
            "fair_value_low": round(exit_fv_low, 2),
            "fair_value_high": round(exit_fv_high, 2),
            "fair_value_range_pct": round(((exit_fv_high - exit_fv_low) / base_fv * 100) if base_fv > 0 else 0, 2),
        } if exit_multiple_included else None,
    }
