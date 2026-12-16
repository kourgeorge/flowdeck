"""Valuation helpers: statements. Re-exported by valuation_tools."""

from typing import Optional, Dict, Any
import json

from ai_engine.processing.numbers import to_finite_float


def _safe_float(value: Any) -> Optional[float]:
    # Statement fields have always read True as 1.0; to_finite_float would give None.
    if isinstance(value, bool):
        value = float(value)
    return to_finite_float(value)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _json_loads_maybe(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            loaded = json.loads(payload)
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}
    return {}


def _sort_reports(reports: Any) -> list[Dict[str, Any]]:
    items = [r for r in (reports or []) if isinstance(r, dict)]
    return sorted(items, key=lambda r: str(r.get("fiscalDateEnding") or ""), reverse=True)


def _statement_reports(statements_payload: Dict[str, Any], statement_key: str, report_key: str) -> list[Dict[str, Any]]:
    return _sort_reports(
        (((statements_payload or {}).get("statements") or {}).get(statement_key) or {}).get("data", {}).get(report_key) or []
    )


def _first_numeric(mapping: Dict[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        value = _safe_float(mapping.get(key))
        if value is not None:
            return value
    return None


def _latest_numeric(reports: list[Dict[str, Any]], *keys: str) -> Optional[float]:
    for report in reports:
        value = _first_numeric(report, *keys)
        if value is not None:
            return value
    return None


def _sum_latest(reports: list[Dict[str, Any]], key: str, count: int = 4) -> Optional[float]:
    values = []
    for report in reports:
        value = _safe_float(report.get(key))
        if value is not None:
            values.append(value)
        if len(values) >= count:
            break
    if not values:
        return None
    return sum(values)


def _cagr(reports: list[Dict[str, Any]], key: str) -> Optional[float]:
    """Growth per year from the oldest to the newest report (newest first).

    This used to keep only positive years, so a loss at either end was
    dropped and a loss in the middle shortened the span: a company that just
    swung to a loss ([-50, 30, 20, 10]) got +73%/yr and a DCF over twice that
    of a steady peer. A CAGR across a loss has no meaning, so when either end
    is missing or not positive we return None rather than guess; losses in
    middle years still count toward the number of years.
    """
    if len(reports) < 2:
        return None
    end = _safe_float(reports[0].get(key))
    start = _safe_float(reports[-1].get(key))
    periods = len(reports) - 1
    if start is None or end is None or start <= 0 or end <= 0:
        return None
    return (end / start) ** (1 / periods) - 1


def _net_debt(
    fundamentals: Dict[str, Any],
    balance_sheet_annual: list[Dict[str, Any]],
    balance_sheet_quarterly: list[Dict[str, Any]],
) -> Optional[float]:
    """Net debt (total debt - cash), or None when it cannot be known.

    Debt and cash used to fall back to 0 when the balance sheet was missing.
    For a company with 30B debt and 1B cash that turned net debt 29B into 0,
    raised the DCF fair value by half and stated "debt ratio 0.0%" as fact.
    Callers must treat None as "unknown", never as zero.
    """
    bs_candidates = balance_sheet_quarterly or balance_sheet_annual
    total_debt = _latest_numeric(
        bs_candidates,
        "totalDebt",
        "longTermDebtAndCapitalLeaseObligation",
        "longTermDebt",
    )
    current_debt = _latest_numeric(bs_candidates, "currentDebt", "currentCapitalLeaseObligation")
    cash = _latest_numeric(
        bs_candidates,
        "cashAndCashEquivalents",
        "cashCashEquivalentsAndShortTermInvestments",
        "cashAndShortTermInvestments",
    )
    if total_debt is None or cash is None:
        # Either half missing (including only cash) makes the statement-based
        # figure a guess; EV - market cap is the only other honest source.
        ev = _first_numeric(fundamentals, "EnterpriseValue")
        market_cap = _first_numeric(fundamentals, "MarketCapitalization")
        if ev is not None and market_cap is not None:
            return float(ev - market_cap)
        return None
    if current_debt is not None and total_debt < current_debt:
        total_debt += current_debt
    return float(total_debt - cash)


def _normalize_fcf_for_growth_stage(
    current_fcf: float,
    operating_cf: Optional[float],
    capex: Optional[float],
    revenue: float,
    is_high_growth: bool = False,
) -> tuple[float, str]:
    """
    Normalize FCF for companies with negative cash flows due to growth investments.
    
    Returns:
        tuple: (normalized_fcf, explanation)
    """
    # If FCF is already positive, no normalization needed
    if current_fcf > 0:
        return current_fcf, "FCF is positive, no normalization needed"
    
    # Case 1: Negative FCF due to high CapEx (growth investments)
    if operating_cf is not None and capex is not None and operating_cf > 0 and capex > operating_cf:
        # Use operating cash flow as proxy, assuming normalized CapEx
        normalized_capex = operating_cf * 0.15  # Assume 15% maintenance CapEx
        normalized_fcf = operating_cf - normalized_capex
        explanation = f"Normalized negative FCF (${current_fcf:,.0f}) by using operating CF (${operating_cf:,.0f}) with normalized CapEx (15% of OpCF)"
        return max(normalized_fcf, revenue * 0.05), explanation
    
    # Case 2: Negative operating cash flow (more concerning). An unreported
    # operating CF is not evidence of a negative one, so it skips this case.
    if operating_cf is not None and operating_cf <= 0:
        # For high-growth companies, estimate based on revenue
        if is_high_growth and revenue > 0:
            normalized_fcf = revenue * 0.08  # Assume 8% FCF margin at maturity
            explanation = f"High-growth company with negative OpCF. Estimated normalized FCF based on 8% of revenue (${revenue:,.0f})"
            return normalized_fcf, explanation
        else:
            # Conservative estimate for struggling companies
            normalized_fcf = max(revenue * 0.03, 1.0) if revenue > 0 else 1.0
            explanation = f"Negative operating cash flow. Using conservative 3% revenue estimate"
            return normalized_fcf, explanation
    
    # Case 3: Small negative FCF
    if current_fcf > -abs(revenue * 0.05):
        normalized_fcf = abs(current_fcf) * 0.5  # Assume temporary issue
        explanation = f"Small negative FCF, assuming temporary. Using 50% of absolute value"
        return max(normalized_fcf, 1.0), explanation
    
    # Default: use small positive value
    return max(revenue * 0.02, 1.0), "Unable to normalize, using 2% of revenue"


def _detect_growth_stage(
    revenue_growth: Optional[float],
    revenue_cagr: Optional[float],
    current_fcf: float,
    operating_cf: Optional[float],
) -> tuple[bool, int]:
    """
    Detect if company is in high-growth stage and determine appropriate projection period.
    
    Returns:
        tuple: (is_high_growth, recommended_projection_years)
    """
    # High growth indicators
    growth_rates = [g for g in [revenue_growth, revenue_cagr] if g is not None]
    avg_growth = sum(growth_rates) / len(growth_rates) if growth_rates else 0.0
    
    is_high_growth = (
        avg_growth > 0.20 or  # 20%+ growth
        (current_fcf < 0 and operating_cf is not None and operating_cf > 0 and avg_growth > 0.15)  # Negative FCF but growing fast
    )
    
    # Determine projection period
    if is_high_growth:
        if avg_growth > 0.30:
            return True, 10  # Very high growth: 10-year projection
        else:
            return True, 7   # High growth: 7-year projection
    else:
        return False, 5  # Mature: standard 5-year projection


def _reverse_dcf_implied_growth(
    current_price: float,
    current_fcf: float,
    wacc: float,
    terminal_growth: float,
    net_debt: float,
    shares_outstanding: float,
    projection_years: int = 5,
) -> Optional[float]:
    """
    Calculate the implied growth rate given the current stock price (reverse DCF).
    
    This helps determine what growth rate the market is pricing in.
    """
    if current_fcf <= 0 or shares_outstanding <= 0:
        return None
    
    # Target enterprise value from current price
    target_equity_value = current_price * shares_outstanding
    target_enterprise_value = target_equity_value + net_debt
    
    # Binary search for implied growth rate
    low, high = -0.10, 0.50  # Search between -10% and 50% growth
    tolerance = 0.0001
    max_iterations = 100
    
    for _ in range(max_iterations):
        mid_growth = (low + high) / 2
        
        # Calculate PV with this growth rate
        fcf = current_fcf
        present_value = 0.0
        
        for year in range(1, projection_years + 1):
            fcf *= (1 + mid_growth)
            present_value += fcf / ((1 + wacc) ** year)
        
        # Terminal value
        spread = max(wacc - terminal_growth, 0.01)
        terminal_fcf = fcf * (1 + terminal_growth)
        terminal_value = terminal_fcf / spread
        present_value += terminal_value / ((1 + wacc) ** projection_years)
        
        # Check if we're close enough
        if abs(present_value - target_enterprise_value) < tolerance * target_enterprise_value:
            return mid_growth
        
        # Adjust search range
        if present_value < target_enterprise_value:
            low = mid_growth
        else:
            high = mid_growth
    
    # Return best estimate if didn't converge
    return (low + high) / 2


def _discounted_cash_flow_value(
    current_fcf: float,
    growth: float,
    wacc: float,
    terminal_growth: float,
    net_debt: float,
    shares_outstanding: float,
    projection_years: int = 5,
) -> float:
    """
    Calculate DCF fair value per share with enhanced negative cash flow handling.
    
    This function properly handles negative cash flows by:
    1. Discounting negative flows (which reduces NPV)
    2. Allowing negative valuations when debt exceeds PV of cash flows
    3. Applying a floor of $1.00 to avoid unrealistic sub-dollar valuations
    
    Args:
        current_fcf: Current free cash flow (can be negative)
        growth: Expected FCF growth rate
        wacc: Weighted average cost of capital (discount rate)
        terminal_growth: Perpetual growth rate for terminal value
        net_debt: Net debt (total debt - cash)
        shares_outstanding: Number of shares outstanding
        projection_years: Number of years to project (default 5, use 7-10 for high-growth)
    
    Returns:
        Fair value per share (minimum $1.00)
    """
    equity_value = _dcf_equity_value(
        current_fcf, growth, wacc, terminal_growth, net_debt, projection_years
    )
    # Calculate per-share value with a floor of $1.00
    # This prevents unrealistic valuations below $1 while still showing
    # when a company is overvalued (negative equity value becomes $1).
    # Callers that blend DCF must check _dcf_equity_value first: the floor is
    # not a real value and must not get weight (T-209).
    per_share_value = equity_value / shares_outstanding
    return max(per_share_value, 1.0)


def _dcf_equity_value(
    current_fcf: float,
    growth: float,
    wacc: float,
    terminal_growth: float,
    net_debt: float,
    projection_years: int = 5,
) -> float:
    """Unfloored DCF equity value (enterprise value minus net debt).

    Not positive when the projected cash flows do not cover net debt; the
    per-share DCF then sits on its $1.00 floor, which is not a real value.
    """
    fcf = current_fcf
    present_value = 0.0
    
    # Project and discount future cash flows (handles negative flows naturally)
    for year in range(1, projection_years + 1):
        fcf *= (1 + growth)
        # Negative cash flows are discounted just like positive ones
        # This reduces the total NPV appropriately
        present_value += fcf / ((1 + wacc) ** year)
    
    # Calculate terminal value
    # Only calculate if terminal FCF is positive
    spread = max(wacc - terminal_growth, 0.01)
    terminal_fcf = fcf * (1 + terminal_growth)
    
    if terminal_fcf > 0:
        terminal_value = terminal_fcf / spread
        present_value += terminal_value / ((1 + wacc) ** projection_years)
    else:
        # If still negative at terminal year, don't add terminal value
        # This is appropriate for companies that may not reach profitability
        pass
    
    # Equity value is enterprise value minus net debt
    return present_value - net_debt
