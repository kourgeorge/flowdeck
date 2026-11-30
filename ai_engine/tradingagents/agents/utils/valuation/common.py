"""Valuation helpers: common. Re-exported by valuation_tools."""

from typing import Optional, Dict, Any
from .statements import (
    _safe_float,
)


DEFAULT_METHOD_WEIGHTS = {
    "DCF": 0.40,
    "P/E Comps": 0.30,
    "EV/EBITDA": 0.30,
}

DEFAULT_SCENARIO_WEIGHTS = {
    "bear": 0.25,
    "base": 0.50,
    "bull": 0.25,
}



def _weighted_base_value(
    dcf_base: float,
    pe_comps_base: Optional[float],
    ev_ebitda_base: Optional[float],
    method_weights: Optional[Dict[str, float]] = None,
) -> float:
    method_weights = method_weights or DEFAULT_METHOD_WEIGHTS
    # EV/EBITDA is None when the company reports no usable EBITDA; its weight is
    # then 0, so it simply contributes nothing.
    ev_contribution = (ev_ebitda_base or 0.0) * method_weights["EV/EBITDA"]
    # Same for P/E comps without a positive EPS or forward P/E.
    pe_contribution = (pe_comps_base or 0.0) * method_weights["P/E Comps"]
    return (
        dcf_base * method_weights["DCF"]
        + pe_contribution
        + ev_contribution
    )


def _valuation_unavailable(
    ticker: str,
    current_price: Optional[float],
    reason: str,
    resolved_shares: Optional[float] = None,
) -> Dict[str, Any]:
    """Return a structured 'valuation unavailable' dict matching the normal return shape."""
    empty_scenarios = {"bear": None, "base": None, "bull": None}
    return {
        "ticker": ticker.upper(),
        "current_price": current_price,
        "dcf": dict(empty_scenarios),
        "pe_comps": dict(empty_scenarios),
        "ev_ebitda": dict(empty_scenarios),
        "valuation_summary": f"Valuation unavailable: {reason}",
        "fair_value_bear": None,
        "fair_value_base": None,
        "fair_value_bull": None,
        "current_discount_pct": None,
        "valuation_score": None,
        "valuation_score_breakdown": {},
        "valuation_conviction": "UNAVAILABLE",
        "valuation_bridge": [],
        "valuation_sensitivity": {},
        "probability_distribution": {},
        "scenario_interpretation": {},
        "valuation_key_assumptions": [f"⚠️ VALUATION_UNAVAILABLE: {reason}"],
        "inputs": {"shares_outstanding": resolved_shares},
        "valuation_available": False,
        "valuation_unavailable_reason": reason,
    }


def _format_scenario_value(value: Any) -> str:
    number = _safe_float(value)
    return "n/a" if number is None else f"${number:,.2f}"


def format_method_scenarios_text(
    dcf: Optional[Dict[str, Any]],
    pe_comps: Optional[Dict[str, Any]],
    ev_ebitda: Optional[Dict[str, Any]],
) -> str:
    """Plain-text bear/base/bull lines per method, with "n/a" for a left-out method.

    A method the tool leaves out (EV/EBITDA without usable EBITDA, DCF for an
    ETF) carries null values; formatting those as $0.00 would read as a real
    fair value, so they print as n/a instead.
    """
    lines = []
    for label, scenarios in (("DCF", dcf), ("P/E Comps", pe_comps), ("EV/EBITDA", ev_ebitda)):
        scenarios = scenarios if isinstance(scenarios, dict) else {}
        values = [scenarios.get(key) for key in ("bear", "base", "bull")]
        if all(_safe_float(v) is None for v in values):
            lines.append(f"{label}: n/a (left out, no usable data)")
            continue
        lines.append(
            f"{label}: bear {_format_scenario_value(values[0])}, "
            f"base {_format_scenario_value(values[1])}, "
            f"bull {_format_scenario_value(values[2])}"
        )
    return "\n".join(lines)
