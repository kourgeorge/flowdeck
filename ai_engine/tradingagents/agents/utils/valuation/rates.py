"""Valuation helpers: rates. Re-exported by valuation_tools."""

from typing import Optional, Dict, Any, List, Tuple


# Used only when the market-rates service has no FRED 10-year yield. It is an
# assumption, not market data, and every caller says so in its output.
_ASSUMED_RISK_FREE_RATE = 0.045
_ASSUMED_RISK_FREE_RATE_SOURCE = "assumed default (FRED 10-year yield unavailable)"


def _fetch_market_rates() -> Optional[Dict[str, Any]]:
    try:
        from ....datasources.info_service_client import get_market_rates
        return get_market_rates()
    except Exception:
        return None


def _risk_free_rate_from(rates: Optional[Dict[str, Any]]) -> Tuple[float, Optional[str]]:
    """
    Return (risk_free_rate, assumption_label) from a get_market_rates() result.

    assumption_label is None when the rate really came from FRED. When FRED
    timed out the service now returns None instead of a made-up 4.5% labelled
    "FRED", so here we fall back to a clearly labelled assumption. We use a
    labelled default rather than refusing, matching how the DCF already handles
    missing growth estimates (a stated fallback plus a warning).
    """
    try:
        if rates:
            risk_free_rate = rates.get("risk_free_rate")
            if risk_free_rate is not None:
                return float(risk_free_rate), None
    except Exception:
        pass
    return _ASSUMED_RISK_FREE_RATE, _ASSUMED_RISK_FREE_RATE_SOURCE


def _risk_free_warning(label: Optional[str], rate: float) -> Optional[str]:
    if label is None:
        return None
    return f"⚠️ WARNING: Risk-free rate {rate*100:.2f}% is an {label}, not market data."


# Used only when the market-rates service is unreachable or returns no premium.
_ASSUMED_MARKET_RISK_PREMIUM = 0.055
_ASSUMED_MARKET_RISK_PREMIUM_SOURCE = "assumed"
# market_rates_service always fills the premium, but when VIX is missing it
# fills it with a historical average and marks it with this field_sources
# value. That is just as much an assumption as our own fallback.
_PREMIUM_ASSUMPTION_SOURCES = {_ASSUMED_MARKET_RISK_PREMIUM_SOURCE, "historical_average_assumption"}


def _market_risk_premium_from(rates: Optional[Dict[str, Any]]) -> Tuple[float, str]:
    """
    Return (market_risk_premium, source) from a get_market_rates() result.

    source is the service's field_sources label ("derived_from_vix" or
    "historical_average_assumption"), or "assumed" when the service gave us
    nothing and we fall back to a fixed 5.5%. Callers use
    _market_risk_premium_warning() to flag the assumption cases.
    """
    try:
        if rates:
            market_risk_premium = rates.get("market_risk_premium")
            if market_risk_premium is not None:
                field_sources = rates.get("field_sources") or {}
                source = field_sources.get("market_risk_premium") or "market_rates_service"
                return float(market_risk_premium), source
    except Exception:
        pass
    return _ASSUMED_MARKET_RISK_PREMIUM, _ASSUMED_MARKET_RISK_PREMIUM_SOURCE


def _get_market_rates_with_sources() -> Tuple[float, Optional[str], float, str]:
    """
    Return (risk_free_rate, risk_free_label, market_risk_premium, premium_source)
    from a single get_market_rates() call.

    get_market_rates() has no cache, so fetching once per tool call halves the
    wait on a slow service and stops one output from mixing a FRED rate with an
    "assumed (service unavailable)" premium when the service flaps between calls.
    """
    rates = _fetch_market_rates()
    return (*_risk_free_rate_from(rates), *_market_risk_premium_from(rates))


def _market_risk_premium_warning(source: Optional[str], premium: float) -> Optional[str]:
    if source not in _PREMIUM_ASSUMPTION_SOURCES:
        return None
    if source == "historical_average_assumption":
        reason = "the market-rates service's historical-average assumption (VIX unavailable)"
    else:
        reason = "an assumed default (market-rates service unavailable)"
    return f"⚠️ WARNING: Market risk premium {premium*100:.2f}% is {reason}, not market data."


def _rate_warnings(
    risk_free_label: Optional[str],
    risk_free_rate: float,
    market_risk_premium_source: Optional[str],
    market_risk_premium: float,
) -> List[str]:
    return [
        w for w in (
            _risk_free_warning(risk_free_label, risk_free_rate),
            _market_risk_premium_warning(market_risk_premium_source, market_risk_premium),
        ) if w
    ]


def _calculate_terminal_growth(
    sector: Optional[str] = None,
    is_high_growth: bool = False,
    revenue_growth: Optional[float] = None
) -> Dict[str, float]:
    """
    Calculate terminal growth rate based on sector characteristics and company growth stage.
    
    Terminal growth represents the perpetual growth rate in the terminal value calculation
    and should reflect long-term sustainable growth considering:
    - Long-term GDP growth (~2.5% for US economy)
    - Sector-specific growth characteristics
    - Company maturity stage (high-growth companies may sustain higher terminal rates)
    
    Args:
        sector: Company sector (e.g., "Technology", "Healthcare")
        is_high_growth: Whether company is in high-growth stage
        revenue_growth: Recent revenue growth rate (as decimal)
    
    Returns:
        Dict with bear/base/bull terminal growth rates
    """
    # Base: Long-term US GDP growth
    base_gdp = 0.025  # 2.5%
    
    # Sector-specific adjustments based on long-term growth characteristics
    sector_adjustments = {
        "Utilities": -0.005,              # 2.0% - Regulated, mature, GDP-like
        "Consumer Staples": 0.000,        # 2.5% - Defensive, GDP-like growth
        "Industrials": 0.000,             # 2.5% - Cyclical but GDP-like long-term
        "Materials": 0.000,               # 2.5% - Commodity-driven, GDP-like
        "Financials": 0.002,              # 2.7% - Slight premium from financial deepening
        "Real Estate": 0.002,             # 2.7% - Population growth, urbanization
        "Energy": 0.003,                  # 2.8% - Global demand growth
        "Healthcare": 0.005,              # 3.0% - Aging demographics, innovation
        "Consumer Discretionary": 0.005,  # 3.0% - Economic growth, rising incomes
        "Technology": 0.010,              # 3.5% - Digital transformation, innovation
        "Communication Services": 0.008,  # 3.3% - Digital adoption, connectivity
    }
    
    sector_adj = sector_adjustments.get(sector, 0.0) if sector else 0.0
    base_terminal = base_gdp + sector_adj
    
    # Growth stage adjustment
    # High-growth companies (>20% revenue growth) that are expanding market share
    # may sustain above-sector terminal growth as they mature
    if is_high_growth and revenue_growth and revenue_growth > 0.20:
        # Add 0.5% premium for high-growth companies, capped at 4.0%
        # Rationale: Market leaders often sustain above-average growth long-term
        base_terminal = min(base_terminal + 0.005, 0.040)
    
    # Generate bear/base/bull scenarios with reasonable bounds
    return {
        "bear": max(base_terminal - 0.010, 0.015),  # -1.0%, minimum 1.5%
        "base": base_terminal,
        "bull": min(base_terminal + 0.010, 0.045)   # +1.0%, maximum 4.5%
    }
