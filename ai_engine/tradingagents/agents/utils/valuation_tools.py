"""
Valuation tools for calculating fair value using multiple methods.
"""

from langchain_core.tools import tool
from typing import Annotated, Optional, Dict, Any, List, Tuple
import json
import logging
import math
from pathlib import Path
from statistics import median, pstdev

logger = logging.getLogger(__name__)

from ...datasources.info_service_client import (
    get_analyst_recommendations,
    get_fundamentals as get_fundamentals_via_service,
    get_quote,
    get_financial_statements,
    require_info_service,
    StatementsUnavailable,
    AnalystDataUnavailable,
)

ANALYST_OUTAGE_WARNING = (
    "Analyst price targets could not be loaded (data provider outage); "
    "multiples exclude analyst targets"
)

# T-258 made get_financial_statements raise on a 5xx/timeout when asked. Without
# that, an outage came back as None/{} and the valuation tools built a full fair
# value from fallback guesses, labelled as if the company reports no cash flow.
STATEMENTS_OUTAGE_REASON = "financial statements could not be loaded right now (data provider unavailable)"
STATEMENTS_OUTAGE_ERROR = (
    "Financial statements could not be loaded right now (data provider unavailable). "
    "This is a temporary outage: do not treat the statement data as missing or "
    "estimate figures from fallbacks."
)


def _get_statements(ticker: str, statement_type: str, freq: str) -> Optional[Dict[str, Any]]:
    """get_financial_statements with raise_on_outage=True (raises StatementsUnavailable).

    Always passes the flag: a stand-in that silently dropped it would turn outage
    detection off, so test fakes must accept it (e.g. via **_kw).
    """
    return get_financial_statements(
        ticker, statement_type=statement_type, freq=freq, raise_on_outage=True
    )


def _get_statements_both_freqs(ticker: str, statement_type: str) -> Optional[Dict[str, Any]]:
    """Annual and quarterly reports merged into one payload (two calls).

    Since T-318 the backend returns only the asked-for freq's list, and callers here
    read annualReports and quarterlyReports from the same payload (e.g. the balance
    sheet's quarterly share count with an annual fallback).
    """
    annual = _get_statements(ticker, statement_type, "annual")
    quarterly = _get_statements(ticker, statement_type, "quarterly")
    if not isinstance(annual, dict) and not isinstance(quarterly, dict):
        return None
    annual = annual if isinstance(annual, dict) else {}
    quarterly = quarterly if isinstance(quarterly, dict) else {}
    ann_st = annual.get("statements") or {}
    qtr_st = quarterly.get("statements") or {}
    merged: Dict[str, Any] = {}
    for key in list(ann_st) + [k for k in qtr_st if k not in ann_st]:
        a, q = ann_st.get(key) or {}, qtr_st.get(key) or {}
        a_data = a.get("data") if isinstance(a.get("data"), dict) else None
        q_data = q.get("data") if isinstance(q.get("data"), dict) else None
        if a_data is None and q_data is None:
            merged[key] = a or q
            continue
        merged[key] = {
            "format": a.get("format") or q.get("format"),
            "data": {
                "annualReports": (a_data or {}).get("annualReports") or [],
                "quarterlyReports": (q_data or {}).get("quarterlyReports") or [],
            },
        }
    base = {k: v for k, v in (annual or quarterly).items() if k not in ("statements", "frequency")}
    return {**base, "statements": merged}


def _statements_outage_json(ticker: str) -> str:
    return json.dumps(
        {"ticker": ticker.upper(), "error": STATEMENTS_OUTAGE_ERROR, "data_unavailable_reason": "statements_outage"},
        indent=2,
    )

# Re-exports: callers and tests import these names (including underscore ones) from here.
from .valuation.statements import (  # noqa: F401
    _cagr,
    _clamp,
    _detect_growth_stage,
    _dcf_equity_value,
    _discounted_cash_flow_value,
    _first_numeric,
    _json_loads_maybe,
    _latest_numeric,
    _net_debt,
    _normalize_fcf_for_growth_stage,
    _reverse_dcf_implied_growth,
    _safe_float,
    _sort_reports,
    _statement_reports,
    _sum_latest,
)
from .valuation.common import (  # noqa: F401
    DEFAULT_METHOD_WEIGHTS,
    DEFAULT_SCENARIO_WEIGHTS,
    _format_scenario_value,
    _valuation_unavailable,
    _weighted_base_value,
    format_method_scenarios_text,
)
from .valuation.rates import (  # noqa: F401
    _ASSUMED_MARKET_RISK_PREMIUM,
    _ASSUMED_MARKET_RISK_PREMIUM_SOURCE,
    _ASSUMED_RISK_FREE_RATE,
    _ASSUMED_RISK_FREE_RATE_SOURCE,
    _PREMIUM_ASSUMPTION_SOURCES,
    _calculate_terminal_growth,
    _fetch_market_rates,
    _get_market_rates_with_sources,
    _market_risk_premium_from,
    _market_risk_premium_warning,
    _rate_warnings,
    _risk_free_rate_from,
    _risk_free_warning,
)
from .valuation.scoring import (  # noqa: F401
    SECTOR_DIVERGENCE_THRESHOLDS,
    _calculate_probability_distribution,
    _calculate_score_components,
    _determine_dynamic_method_weights,
    _deterministic_score,
    _interpret_scenarios,
)
from .valuation.bridge import (  # noqa: F401
    _build_sensitivity_analysis,
    _build_valuation_bridge,
)
from .valuation.peers import (  # noqa: F401
    _EXCLUDED_NAME_KEYWORDS,
    _EXCLUDED_TICKER_SUFFIXES,
    _INDEX_ETF_NAME_KEYWORDS,
    _STOCKS_JSON_PATH,
    _average_metric,
    _build_index_etf_valuation,
    _candidate_rank,
    _extract_company_profile,
    _is_candidate_ticker_allowed,
    _is_index_or_etf,
    _load_stocks_universe,
    _normalize_text,
    _normalize_upper,
    _peer_metric_entry,
    get_peer_comparables,
)


# Above this, a "share count" is almost certainly a balance-sheet dollar figure
# misread as shares (Berkshire, the widest-held US large cap, is under 30B).
_MAX_PLAUSIBLE_SHARES_OUTSTANDING = 50_000_000_000


def calculate_multi_method_valuation_data(
    *,
    ticker: str,
    current_price: float,
    fundamentals: Dict[str, Any],
    statements_payload: Dict[str, Any],
    analyst_recommendations: Optional[Dict[str, Any]] = None,
    analyst_data_unavailable: bool = False,
) -> Dict[str, Any]:
    """analyst_data_unavailable: the analyst endpoint had an outage (not "no coverage").
    The multiples are still built from the company's own P/E and EV/EBITDA, but the
    result says the analyst targets are missing, so a base case that moved without
    them is not read as the full picture.
    """
    if _is_index_or_etf(fundamentals):
        return _build_index_etf_valuation(
            ticker=ticker,
            current_price=current_price,
            fundamentals=fundamentals,
            analyst_recommendations=analyst_recommendations,
        )

    balance_sheet_annual = _statement_reports(statements_payload, "balance_sheet", "annualReports")
    balance_sheet_quarterly = _statement_reports(statements_payload, "balance_sheet", "quarterlyReports")
    cashflow_annual = _statement_reports(statements_payload, "cashflow", "annualReports")
    cashflow_quarterly = _statement_reports(statements_payload, "cashflow", "quarterlyReports")
    income_annual = _statement_reports(statements_payload, "income_statement", "annualReports")

    shares_outstanding = _first_numeric(fundamentals, "SharesOutstanding")
    if shares_outstanding is None:
        shares_outstanding = _latest_numeric(balance_sheet_quarterly or balance_sheet_annual, "shareIssued", "ordinarySharesNumber")

    if (
        shares_outstanding is None
        or shares_outstanding <= 0
        or shares_outstanding > _MAX_PLAUSIBLE_SHARES_OUTSTANDING
    ):
        reason = f"shares_outstanding could not be reliably resolved (got: {shares_outstanding})"
        logger.warning("[%s] %s — refusing to compute valuation", ticker, reason)
        return _valuation_unavailable(ticker, current_price, reason, resolved_shares=shares_outstanding)

    # Extract FCF and its components for negative cash flow analysis
    current_fcf, _ = _derive_current_fcf(cashflow_annual, cashflow_quarterly)
    operating_cf = _latest_numeric(cashflow_annual, *_OPERATING_CF_KEYS)
    capex_raw = _latest_numeric(cashflow_annual, *_CAPEX_KEYS)
    capex = abs(capex_raw) if capex_raw is not None else None
    revenue_ttm = _first_numeric(fundamentals, "RevenueTTM") or _latest_numeric(income_annual, "totalRevenue") or 0.0
    fcf_estimated = False
    if current_fcf is None:
        # No cash-flow statement (e.g. the statements call failed and came back
        # as {}). Only estimate FCF from a real reported ProfitMargin; a made-up
        # margin would put an invented number at the heart of the DCF.
        profit_margin = _first_numeric(fundamentals, "ProfitMargin")
        if profit_margin is None or revenue_ttm <= 0:
            reason = (
                "no reported free cash flow (or operating cash flow and capex) and "
                "no reported ProfitMargin/RevenueTTM to estimate free cash flow from"
            )
            logger.warning("[%s] %s — refusing to compute valuation", ticker, reason)
            return _valuation_unavailable(ticker, current_price, reason, resolved_shares=shares_outstanding)
        current_fcf = revenue_ttm * profit_margin * 0.9
        fcf_estimated = True
    current_fcf = float(current_fcf)
    
    # Detect growth stage and determine projection period
    revenue_growth = _first_numeric(fundamentals, "QuarterlyRevenueGrowthYOY")
    earnings_growth = _first_numeric(fundamentals, "QuarterlyEarningsGrowthYOY")
    revenue_cagr = _cagr(income_annual, "totalRevenue")
    earnings_cagr = _cagr(income_annual, "netIncome")
    
    is_high_growth, projection_years = _detect_growth_stage(
        revenue_growth, revenue_cagr, current_fcf, operating_cf
    )
    
    # Handle negative FCF scenarios
    fcf_normalization_note = None
    original_fcf = current_fcf
    if current_fcf < 0:
        normalized_fcf, explanation = _normalize_fcf_for_growth_stage(
            current_fcf, operating_cf, capex, revenue_ttm, is_high_growth
        )
        fcf_normalization_note = {
            "original_fcf": original_fcf,
            "normalized_fcf": normalized_fcf,
            "explanation": explanation,
            "is_high_growth": is_high_growth,
        }
        # Use normalized FCF for valuation but keep original for reporting
        current_fcf_for_valuation = normalized_fcf
    else:
        current_fcf_for_valuation = current_fcf
    # Collect growth samples with metadata for weighted averaging
    growth_samples = [g for g in [revenue_growth, earnings_growth, revenue_cagr, earnings_cagr] if g is not None]
    
    # Track data availability for transparency
    growth_data_source = []
    if revenue_growth is not None:
        growth_data_source.append("revenue_growth_yoy")
    if earnings_growth is not None:
        growth_data_source.append("earnings_growth_yoy")
    if revenue_cagr is not None:
        growth_data_source.append("revenue_cagr")
    if earnings_cagr is not None:
        growth_data_source.append("earnings_cagr")
    
    if growth_samples:
        # Use weighted average favoring more recent metrics
        # Order: revenue_growth (most recent), earnings_growth, revenue_cagr, earnings_cagr
        weights = [0.35, 0.30, 0.20, 0.15][:len(growth_samples)]
        weights_sum = sum(weights)
        weighted_growth = sum(g * w for g, w in zip(growth_samples, weights)) / weights_sum
        
        # Calculate growth volatility for dynamic scenario spreads
        if len(growth_samples) >= 2:
            growth_volatility = pstdev(growth_samples)
            # Use 1.5 standard deviations for bear/bull scenarios
            bear_spread = min(1.5 * growth_volatility, 0.10)  # Cap at 10%
            bull_spread = min(1.5 * growth_volatility, 0.10)
        else:
            # Fallback to moderate spread if insufficient data
            bear_spread = 0.05
            bull_spread = 0.05
        
        base_growth = weighted_growth
    else:
        # FALLBACK: No growth data available - use conservative estimate
        # This is a FALLBACK ONLY - LLM should note data limitation
        base_growth = 0.08
        bear_spread = 0.03
        bull_spread = 0.03
        growth_data_source = ["FALLBACK_ESTIMATE"]
    
    # Apply dynamic clamping based on company growth stage
    if is_high_growth:
        # High-growth companies: 10-40% range
        base_growth = _clamp(base_growth, 0.10, 0.40)
        bear_growth = _clamp(base_growth - bear_spread, 0.05, 0.35)
        bull_growth = _clamp(base_growth + bull_spread, 0.15, 0.50)
    else:
        # Mature companies: 2-20% range
        base_growth = _clamp(base_growth, 0.02, 0.20)
        bear_growth = _clamp(base_growth - bear_spread, 0.00, 0.15)
        bull_growth = _clamp(base_growth + bull_spread, 0.04, 0.25)

    reported_beta = _first_numeric(fundamentals, "Beta")
    beta_estimated = reported_beta is None
    beta = _clamp(1.1 if beta_estimated else reported_beta, 0.8, 2.0)
    # Fetch current risk-free rate from FRED (10-year treasury)
    risk_free_rate, risk_free_label, market_risk_premium, market_risk_premium_source = _get_market_rates_with_sources()
    cost_of_equity = risk_free_rate + beta * market_risk_premium
    # Net debt feeds the DCF equity bridge and EV/EBITDA directly. If it is
    # unknown (no balance sheet debt/cash and no EnterpriseValue), using 0
    # would hand out a plausible-looking but wrong fair value, so refuse.
    net_debt = _net_debt(fundamentals, balance_sheet_annual, balance_sheet_quarterly)
    if net_debt is None:
        reason = (
            "net debt could not be determined: no balance-sheet total debt and cash, "
            "and no EnterpriseValue/MarketCapitalization reported"
        )
        logger.warning("[%s] %s — refusing to compute valuation", ticker, reason)
        return _valuation_unavailable(ticker, current_price, reason, resolved_shares=shares_outstanding)
    reported_total_debt = _latest_numeric(balance_sheet_quarterly or balance_sheet_annual, "totalDebt", "longTermDebtAndCapitalLeaseObligation", "longTermDebt")
    debt_estimated = reported_total_debt is None
    # Without a reported total debt, net debt from EV - market cap is a floor
    # on gross debt; it is used only for the WACC weight and flagged ESTIMATED.
    total_debt = max(net_debt, 0.0) if debt_estimated else reported_total_debt
    interest_expense = abs(_latest_numeric(income_annual, "interestExpense", "netInterestIncome") or 0.0)
    pretax_income = abs(_latest_numeric(income_annual, "pretaxIncome", "incomeBeforeTax") or 0.0)
    income_tax = abs(_latest_numeric(income_annual, "taxProvision", "incomeTaxExpense") or 0.0)
    tax_rate = _clamp((income_tax / pretax_income) if pretax_income > 0 else 0.15, 0.10, 0.25)
    cost_of_debt = _clamp((interest_expense / total_debt) if total_debt > 0 and interest_expense > 0 else 0.05, 0.03, 0.09)
    market_cap = _first_numeric(fundamentals, "MarketCapitalization")
    if market_cap is None:
        market_cap = current_price * shares_outstanding
    market_cap = max(market_cap or 1.0, 1.0)  # Ensure market_cap is never None or zero
    debt_weight = _clamp(total_debt / max(total_debt + market_cap, 1.0), 0.0, 0.35)
    wacc_base = _clamp((1 - debt_weight) * cost_of_equity + debt_weight * cost_of_debt * (1 - tax_rate), 0.08, 0.13)
    wacc_bear = _clamp(wacc_base + 0.01, 0.09, 0.14)
    wacc_bull = _clamp(wacc_base - 0.01, 0.07, 0.12)
    
    # Calculate dynamic terminal growth based on sector and growth stage
    sector = fundamentals.get("Sector") or fundamentals.get("sector")
    terminal_growth = _calculate_terminal_growth(
        sector=sector,
        is_high_growth=is_high_growth,
        revenue_growth=revenue_growth
    )

    debt_ratio = total_debt / max(total_debt + market_cap, 1.0)
    
    # Calculate DCF with appropriate projection period for growth stage
    dcf = {
        "bear": _discounted_cash_flow_value(
            current_fcf_for_valuation, bear_growth, wacc_bear,
            terminal_growth["bear"], net_debt, shares_outstanding, projection_years
        ),
        "base": _discounted_cash_flow_value(
            current_fcf_for_valuation, base_growth, wacc_base,
            terminal_growth["base"], net_debt, shares_outstanding, projection_years
        ),
        "bull": _discounted_cash_flow_value(
            current_fcf_for_valuation, bull_growth, wacc_bull,
            terminal_growth["bull"], net_debt, shares_outstanding, projection_years
        ),
    }
    
    # Test the real equity value, not "per-share <= $1": a penny stock can have
    # a genuine sub-dollar DCF, but when cash flows do not cover net debt the
    # $1.00 above is only the floor and must not be blended (T-209).
    # The same test runs per scenario (T-231): an indebted company can keep a
    # positive base DCF while the bear case (lower growth, higher WACC) no
    # longer covers net debt; that bear $1.00 is the floor, not a value.
    scenario_wacc = {"bear": wacc_bear, "base": wacc_base, "bull": wacc_bull}
    scenario_growth = {"bear": bear_growth, "base": base_growth, "bull": bull_growth}
    dcf_equity_values = {
        scenario: _dcf_equity_value(
            current_fcf_for_valuation, scenario_growth[scenario], scenario_wacc[scenario],
            terminal_growth[scenario], net_debt, projection_years
        )
        for scenario in ("bear", "base", "bull")
    }
    dcf_available = dcf_equity_values["base"] > 0
    if not dcf_available:
        dcf = {"bear": None, "base": None, "bull": None}
    dcf_excluded_scenarios = [
        scenario for scenario in ("bear", "bull")
        if dcf_available and dcf_equity_values[scenario] <= 0
    ]
    for scenario in dcf_excluded_scenarios:
        dcf[scenario] = None

    # Calculate reverse DCF (implied growth rate from current price)
    implied_growth = _reverse_dcf_implied_growth(
        current_price, current_fcf_for_valuation, wacc_base,
        terminal_growth["base"], net_debt, shares_outstanding, projection_years
    )

    raw_eps = _first_numeric(fundamentals, "EPS")
    if raw_eps is None:
        net_income = _latest_numeric(income_annual, "netIncome")
        if net_income is not None and shares_outstanding > 0:
            raw_eps = net_income / shares_outstanding
    # Keep the real EPS (possibly None or negative). It used to be floored at
    # $0.01, which fed a $0.01 forward EPS and a 20x default into P/E comps.
    eps = raw_eps
    trailing_pe = _first_numeric(fundamentals, "TrailingPE") or (current_price / raw_eps if raw_eps and raw_eps > 0 else None)
    forward_pe = _first_numeric(fundamentals, "ForwardPE")
    analyst_recommendations = analyst_recommendations or {}
    price_targets = (analyst_recommendations.get("price_targets") or {}) if isinstance(analyst_recommendations, dict) else {}
    target_low = _safe_float(price_targets.get("low"))
    target_avg = _safe_float(price_targets.get("average"))
    target_high = _safe_float(price_targets.get("high"))
    if forward_pe and forward_pe > 0:
        forward_eps = current_price / forward_pe
    elif eps is not None and eps > 0:
        forward_eps = eps * (1 + base_growth)
    else:
        forward_eps = None
    pe_available = forward_eps is not None and forward_eps > 0
    pe_multiple_defaulted = False
    if pe_available:
        implied_target_pe_low = (target_low / forward_eps) if target_low and target_low > 0 else None
        implied_target_pe_avg = (target_avg / forward_eps) if target_avg and target_avg > 0 else None
        implied_target_pe_high = (target_high / forward_eps) if target_high and target_high > 0 else None
        base_pe_values = [v for v in [forward_pe, trailing_pe, implied_target_pe_avg] if v is not None]
        pe_multiple_defaulted = not base_pe_values
        base_pe = median(base_pe_values) if base_pe_values else 20.0
        bear_pe_values = [v for v in [base_pe * 0.85, implied_target_pe_low] if v is not None]
        bear_pe = median(bear_pe_values) if bear_pe_values else base_pe * 0.85
        bull_pe_values = [v for v in [base_pe * 1.15, implied_target_pe_high] if v is not None]
        bull_pe = median(bull_pe_values) if bull_pe_values else base_pe * 1.15
        pe_comps = {
            "bear": max(forward_eps * bear_pe, 0.01),
            "base": max(forward_eps * base_pe, 0.01),
            "bull": max(forward_eps * bull_pe, 0.01),
        }
    else:
        pe_comps = {"bear": None, "base": None, "bull": None}

    # Keep the real EBITDA (possibly None). It used to be defaulted to $1 or
    # FCF/0.75, which then got the EV/EBITDA *boost* in the weighting and
    # produced fair values of $0.01 that dominated the blend.
    ebitda = _first_numeric(fundamentals, "EBITDA") or _latest_numeric(income_annual, "ebitda")
    ebitda_available = ebitda is not None and ebitda > 0
    if not ebitda_available:
        ebitda = None
    current_ev_to_ebitda = _first_numeric(fundamentals, "EVToEBITDA")
    if current_ev_to_ebitda is None:
        enterprise_value = _first_numeric(fundamentals, "EnterpriseValue")
        if enterprise_value is not None and ebitda_available:
            current_ev_to_ebitda = enterprise_value / ebitda
    ev_multiple_defaulted = current_ev_to_ebitda is None
    current_ev_to_ebitda = max(current_ev_to_ebitda or 14.0, 1.0)
    implied_ev_mult_low = ((target_low * shares_outstanding + net_debt) / ebitda) if target_low and ebitda_available else None
    implied_ev_mult_avg = ((target_avg * shares_outstanding + net_debt) / ebitda) if target_avg and ebitda_available else None
    implied_ev_mult_high = ((target_high * shares_outstanding + net_debt) / ebitda) if target_high and ebitda_available else None
    base_ev_mult_values = [v for v in [current_ev_to_ebitda, implied_ev_mult_avg] if v is not None]
    base_ev_mult = median(base_ev_mult_values) if base_ev_mult_values else current_ev_to_ebitda
    bear_ev_mult_values = [v for v in [base_ev_mult * 0.85, implied_ev_mult_low] if v is not None]
    bear_ev_mult = median(bear_ev_mult_values) if bear_ev_mult_values else base_ev_mult * 0.85
    bull_ev_mult_values = [v for v in [base_ev_mult * 1.15, implied_ev_mult_high] if v is not None]
    bull_ev_mult = median(bull_ev_mult_values) if bull_ev_mult_values else base_ev_mult * 1.15
    # No $0.01 floor (T-231): when EBITDA x multiple does not cover net debt
    # the equity has no positive value, and $0.01 was blended as if it were
    # one. A non-positive base drops the method (like the DCF in T-209); a
    # non-positive bear or bull leaves just that scenario out.
    ev_ebitda_excluded_scenarios = []
    ev_ebitda_base_negative = False
    if ebitda_available:
        ev_ebitda = {
            "bear": ((ebitda * bear_ev_mult) - net_debt) / shares_outstanding,
            "base": ((ebitda * base_ev_mult) - net_debt) / shares_outstanding,
            "bull": ((ebitda * bull_ev_mult) - net_debt) / shares_outstanding,
        }
        if ev_ebitda["base"] <= 0:
            ev_ebitda_base_negative = True
            ebitda_available = False
            ev_ebitda = {"bear": None, "base": None, "bull": None}
        else:
            ev_ebitda_excluded_scenarios = [
                scenario for scenario in ("bear", "bull") if ev_ebitda[scenario] <= 0
            ]
            for scenario in ev_ebitda_excluded_scenarios:
                ev_ebitda[scenario] = None
    else:
        ev_ebitda = {"bear": None, "base": None, "bull": None}

    # With both comps methods out, DCF is all that is left. If it has no
    # positive equity value (it was dropped above) there is no real value to show.
    if not pe_available and not ebitda_available and not dcf_available:
        reason = (
            "no positive EPS or forward P/E, no positive EBITDA, and the DCF "
            "has no positive equity value"
        )
        logger.warning("[%s] %s — refusing to compute valuation", ticker, reason)
        return _valuation_unavailable(ticker, current_price, reason, resolved_shares=shares_outstanding)

    method_weights = _determine_dynamic_method_weights(
        sector=sector,
        is_high_growth=is_high_growth,
        current_fcf=original_fcf,
        current_fcf_for_valuation=current_fcf_for_valuation,
        fcf_normalization_note=fcf_normalization_note,
        growth_samples=growth_samples,
        growth_data_source=growth_data_source,
        eps=raw_eps,
        trailing_pe=trailing_pe,
        forward_pe=forward_pe,
        # EBITDA can be positive while EV/EBITDA was still dropped (it does
        # not cover net debt); the weighting must then see it as missing.
        ebitda=ebitda if ebitda_available else None,
        total_debt=total_debt,
        market_cap=market_cap,
        revenue_ttm=revenue_ttm,
        fcf_estimated=fcf_estimated,
        dcf_available=dcf_available,
    )

    valuation_summary = calculate_valuation_summary(
        dcf=dcf,
        pe_comps=pe_comps,
        ev_ebitda=ev_ebitda,
        method_weights=method_weights,
    )
    fair_value_bear = valuation_summary["weighted_avg"]["bear"]
    fair_value_base = valuation_summary["weighted_avg"]["base"]
    fair_value_bull = valuation_summary["weighted_avg"]["bull"]
    current_discount_pct = ((fair_value_base - current_price) / fair_value_base * 100.0) if fair_value_base > 0 else 0.0
    # A bear or bull fair value is None when a weighted method has no real
    # value in that scenario (T-231). The scenario-based extras need all three.
    all_scenarios_valued = fair_value_bear is not None and fair_value_bull is not None
    
    # Calculate method dispersion
    base_values = [v for v in (dcf["base"], pe_comps["base"], ev_ebitda["base"]) if v is not None]
    dispersion = (pstdev(base_values) / max(sum(base_values) / len(base_values), 1e-9)) if len(base_values) >= 2 else 0.0
    
    # Enhanced conviction scoring with data quality factors
    data_quality_score = 1.0
    if fcf_normalization_note:
        data_quality_score *= 0.85  # Penalize normalized FCF (higher uncertainty)
    if growth_samples and len(growth_samples) < 2:
        data_quality_score *= 0.90  # Penalize limited growth data
    if fcf_estimated:
        data_quality_score *= 0.70  # FCF estimated from ProfitMargin, not reported
    if not pe_available:
        data_quality_score *= 0.90  # P/E comps dropped
    elif pe_multiple_defaulted:
        data_quality_score *= 0.85  # P/E comps uses the assumed 20x multiple
    if not ebitda_available:
        data_quality_score *= 0.90  # EV/EBITDA dropped, only two methods left
    elif ev_multiple_defaulted:
        data_quality_score *= 0.85  # EV/EBITDA uses the assumed 14x multiple
    if not dcf_available:
        data_quality_score *= 0.90  # DCF dropped (no positive equity value)
    if beta_estimated:
        data_quality_score *= 0.90  # Beta not reported, cost of equity uses 1.1
    if debt_estimated:
        data_quality_score *= 0.90  # WACC debt weight from EV - market cap
    
    # Adjust dispersion for data quality
    adjusted_dispersion = dispersion / data_quality_score
    if len(base_values) < 2:
        # One method cannot establish cross-method confidence. Dispersion is 0
        # here only because there is nothing to compare against, which would
        # otherwise read as perfect agreement and give a loss-maker valued by
        # DCF alone "high" conviction (same rule as the ETF path in peers.py).
        valuation_conviction = "low"
    else:
        valuation_conviction = (
            "high" if adjusted_dispersion < 0.15
            else "medium" if adjusted_dispersion < 0.30
            else "low"
        )
    
    # Validations for extreme values
    if any(v is not None and v <= 0 for v in dcf.values()):
        logger.warning(f"{ticker}: Negative or zero DCF values detected - {dcf}")
    if any(v is not None and v > 200 for v in pe_comps.values()):
        logger.warning(f"{ticker}: Extreme P/E multiples (>200) detected - {pe_comps}")
    if any(v is not None and v > 100 for v in ev_ebitda.values()):
        logger.warning(f"{ticker}: Extreme EV/EBITDA multiples (>100) detected - {ev_ebitda}")
    if abs(current_discount_pct) > 80:
        logger.warning(f"{ticker}: Extreme discount/premium (>{abs(current_discount_pct):.1f}%) - may indicate data issues")
    
    # Calculate score with conviction adjustment
    valuation_score = _deterministic_score(current_discount_pct, valuation_conviction)
    valuation_bridge = _build_valuation_bridge(
        current_price=current_price,
        fair_value_base=fair_value_base,
        dcf_base=dcf["base"],
        pe_comps_base=pe_comps["base"],
        ev_ebitda_base=ev_ebitda["base"],
        method_weights=method_weights,
    )
    valuation_sensitivity = _build_sensitivity_analysis(
        current_fcf=current_fcf_for_valuation,
        base_growth=base_growth,
        wacc_base=wacc_base,
        terminal_growth_base=terminal_growth["base"],
        net_debt=net_debt,
        shares_outstanding=shares_outstanding,
        pe_comps_base=pe_comps["base"],
        ev_ebitda_base=ev_ebitda["base"],
        dcf_base=dcf["base"],
        base_ev_multiple=base_ev_mult,
        ebitda=ebitda,
        beta=beta,
        growth_samples=growth_samples,
        method_weights=method_weights,
        ev_multiple_defaulted=ev_multiple_defaulted,
    )
    
    # Calculate sensitivity range for score components
    try:
        # exit_multiple is None when EV/EBITDA is excluded; skip it rather
        # than fall back to the 15% default range.
        # The DCF-input rows are None too when DCF is left out (T-209).
        sensitivity_keys = [
            key
            for key in ("fcf_growth_rate", "wacc", "terminal_growth", "exit_multiple")
            if valuation_sensitivity[key] is not None
        ]
        sensitivity_values = [
            valuation_sensitivity[key][bound]
            for key in sensitivity_keys
            for bound in ("fair_value_low", "fair_value_high")
        ]
        if not sensitivity_values:
            # DCF and EV/EBITDA both left out: no input row moves fair value,
            # so use the P/E bear/bull spread instead of a default 15%.
            sensitivity_values = [v for v in (fair_value_bear, fair_value_bull) if v is not None]
        sensitivity_range_pct = ((max(sensitivity_values) - min(sensitivity_values)) / fair_value_base * 100) if fair_value_base > 0 and sensitivity_values else 0
    except (KeyError, TypeError, ValueError) as e:
        logger.warning(f"{ticker}: Error calculating sensitivity range: {e}")
        sensitivity_range_pct = 15.0  # Default fallback
        sensitivity_values = [v for v in (fair_value_bear, fair_value_bull) if v is not None]
    
    # Calculate score breakdown with explicit components
    try:
        score_breakdown = _calculate_score_components(
            current_discount_pct=current_discount_pct,
            method_dispersion=dispersion,
            sensitivity_range_pct=sensitivity_range_pct,
            data_quality_score=data_quality_score,
            sector=sector,
            peer_deviation=None,  # TODO: Add peer deviation calculation if peer data available
            method_count=len(base_values),
        )
    except Exception as e:
        logger.warning(f"{ticker}: Error calculating score breakdown: {e}")
        score_breakdown = {
            "method_agreement": 1.0,
            "sensitivity_stability": 1.0,
            "data_quality": 1.0,
            "assumption_realism": 1.0,
            "peer_consistency": 1.0,
            "total_score": valuation_score,
            "explanation": f"Score breakdown calculation failed: {str(e)}. Using simplified score."
        }
    
    # Calculate probability distribution (P10/P50/P90)
    # Without a bear or bull fair value there is no honest distribution or
    # scenario reading; leave them empty ({} like _valuation_unavailable())
    # rather than invent the missing end.
    if not all_scenarios_valued:
        probability_distribution = {}
        scenario_interpretation = {}
    else:
        try:
            probability_distribution = _calculate_probability_distribution(
                current_price=current_price,
                bear=fair_value_bear,
                base=fair_value_base,
                bull=fair_value_bull,
                sensitivity_low=min(sensitivity_values) if sensitivity_values else fair_value_bear,
                sensitivity_high=max(sensitivity_values) if sensitivity_values else fair_value_bull,
            )
        except Exception as e:
            logger.warning(f"{ticker}: Error calculating probability distribution: {e}")
            probability_distribution = {
                "p10": fair_value_bear * 0.9,
                "p25": fair_value_bear,
                "p50": fair_value_base,
                "p75": fair_value_bull,
                "p90": fair_value_bull * 1.1,
                "expected_value": fair_value_base,
                "downside_risk_pct": ((current_price - fair_value_bear) / current_price * 100) if current_price > 0 else 0,
                "upside_potential_pct": ((fair_value_bull - current_price) / current_price * 100) if current_price > 0 else 0,
                # The ratio was never computed here; a hard-coded 1.0 read as
                # "balanced" whatever the numbers were. Leave it None.
                "risk_reward_ratio": None,
            }
            if probability_distribution["downside_risk_pct"] <= 0:
                probability_distribution["no_downside_to_p10"] = True

        # Interpret scenarios with market expectations
        try:
            scenario_interpretation = _interpret_scenarios(
                current_price=current_price,
                bear=fair_value_bear,
                base=fair_value_base,
                bull=fair_value_bull,
                implied_growth=implied_growth,
                base_growth=base_growth,
            )
        except Exception as e:
            logger.warning(f"{ticker}: Error calculating scenario interpretation: {e}")
            scenario_interpretation = {
                "market_implied_scenario": "base",
                "market_implied_probability_pct": 50.0,
                "expected_return_pct": ((fair_value_base - current_price) / current_price * 100) if current_price > 0 else 0,
                "downside_protection_pct": ((current_price - fair_value_bear) / current_price * 100) if current_price > 0 else 0,
                "upside_capture_pct": ((fair_value_bull - current_price) / current_price * 100) if current_price > 0 else 0,
                # Same as above: not computed, so None rather than a made-up 1.0.
                "asymmetry_ratio": None,
                "interpretation": f"Scenario interpretation calculation failed: {str(e)}. Using simplified analysis."
            }
            if scenario_interpretation["downside_protection_pct"] <= 0:
                scenario_interpretation["no_downside_to_bear"] = True

    debt_ratio_text = (
        "debt ratio unknown, no total debt reported"
        if debt_estimated
        else f"debt ratio {debt_ratio*100:.1f}%"
    )
    # Build key assumptions with data source transparency
    key_assumptions = [
        f"DCF projection period: {projection_years} years ({'high-growth' if is_high_growth else 'mature'} company)",
        f"FCF growth: bear {bear_growth*100:.1f}%, base {base_growth*100:.1f}%, bull {bull_growth*100:.1f}% (source: {', '.join(growth_data_source)})",
        f"WACC: bear {wacc_bear*100:.1f}%, base {wacc_base*100:.1f}%, bull {wacc_bull*100:.1f}% (from market rates: risk-free {risk_free_rate*100:.2f}%, MRP {market_risk_premium*100:.2f}%)",
        f"Terminal growth: bear {terminal_growth['bear']*100:.1f}%, base {terminal_growth['base']*100:.1f}%, bull {terminal_growth['bull']*100:.1f}% (sector-based: {sector or 'Unknown'})",
    ]
    if not dcf_available:
        key_assumptions.append(
            "DCF excluded (weight 0%): projected cash flows do not cover net debt "
            "(no positive equity value)"
        )
    key_assumptions += [
        (
            f"Forward EPS used for P/E comps: {forward_eps:.2f}"
            if pe_available
            else "P/E Comps excluded (weight 0%): no positive EPS and no forward P/E (left out)"
        ),
        (
            f"Base EV/EBITDA multiple: {base_ev_mult:.2f}x"
            if ebitda_available
            else (
                "EV/EBITDA excluded (weight 0%): EBITDA x multiple does not cover "
                "net debt (no positive equity value)"
            )
            if ev_ebitda_base_negative
            else "EV/EBITDA excluded (weight 0%): EBITDA not reported or not positive"
        ),
        "Method weights: "
        f"DCF {method_weights['DCF']*100:.1f}%, "
        f"P/E Comps {method_weights['P/E Comps']*100:.1f}%, "
        f"EV/EBITDA {method_weights['EV/EBITDA']*100:.1f}% "
        f"(dynamic by company profile: sector={sector or 'Unknown'}, "
        f"{'high-growth' if is_high_growth else 'mature'}, "
        f"FCF {'estimated' if fcf_estimated else 'normalized' if fcf_normalization_note else 'reported'}, "
        f"{debt_ratio_text})",
    ]
    for scenario, value in (("bear", fair_value_bear), ("bull", fair_value_bull)):
        if value is not None:
            continue
        reasons = []
        if scenario in dcf_excluded_scenarios:
            reasons.append(f"DCF {scenario} cash flows do not cover net debt")
        if scenario in ev_ebitda_excluded_scenarios:
            reasons.append(f"EV/EBITDA {scenario} EBITDA x multiple does not cover net debt")
        if not reasons:
            reasons.append(f"a weighted method has no {scenario}-case value")
        key_assumptions.append(f"{scenario.capitalize()} case n/a: {'; '.join(reasons)}")
    
    # Add negative FCF context if applicable
    if fcf_normalization_note:
        key_assumptions.insert(1, f"⚠️ Negative FCF normalized: {fcf_normalization_note['explanation']}")
    
    if fcf_estimated:
        key_assumptions.insert(1, (
            "⚠️ ESTIMATED FCF: no reported FCF (or operating cash flow and capex); FCF estimated as "
            "RevenueTTM x reported ProfitMargin x 0.9. DCF weight reduced."
        ))
    if pe_available and pe_multiple_defaulted:
        key_assumptions.append(
            "⚠️ ESTIMATED P/E multiple: no ForwardPE, TrailingPE or analyst target reported; "
            "assumed a default 20.0x multiple."
        )
    if ebitda_available and ev_multiple_defaulted:
        key_assumptions.append(
            "⚠️ ESTIMATED EV/EBITDA multiple: no EVToEBITDA or EnterpriseValue reported; "
            "assumed a default 14.0x multiple."
        )

    if beta_estimated:
        key_assumptions.append(
            "⚠️ ESTIMATED Beta: no Beta reported; cost of equity assumes a default beta of 1.1."
        )
    if debt_estimated:
        key_assumptions.append(
            "⚠️ ESTIMATED debt: no total debt on the balance sheet; WACC debt weight uses "
            "net debt from EnterpriseValue - MarketCapitalization as a lower bound."
        )

    # Add implied growth from reverse DCF
    if implied_growth is not None:
        key_assumptions.append(f"Market-implied growth rate (reverse DCF): {implied_growth*100:.1f}%")
    
    # Add data quality warning if using fallback estimates
    if "FALLBACK_ESTIMATE" in growth_data_source:
        key_assumptions.append("⚠️ WARNING: Growth estimates unavailable - using conservative fallback (8%). Valuation reliability is LOW.")
    key_assumptions.extend(_rate_warnings(risk_free_label, risk_free_rate, market_risk_premium_source, market_risk_premium))

    analyst_price_targets: Dict[str, Any] = {"low": target_low, "average": target_avg, "high": target_high}
    warnings: List[str] = []
    if analyst_data_unavailable:
        key_assumptions.append(ANALYST_OUTAGE_WARNING)
        warnings.append(ANALYST_OUTAGE_WARNING)
        # Plain None targets read as "no analyst coverage"; say they failed to load.
        analyst_price_targets["unavailable"] = True

    result = {
        "ticker": ticker.upper(),
        "current_price": current_price,
        "dcf": dcf,
        "pe_comps": pe_comps,
        "ev_ebitda": ev_ebitda,
        "valuation_summary": valuation_summary,
        "fair_value_bear": fair_value_bear,
        "fair_value_base": fair_value_base,
        "fair_value_bull": fair_value_bull,
        "current_discount_pct": current_discount_pct,
        "valuation_score": valuation_score,
        "valuation_score_breakdown": score_breakdown,
        "valuation_conviction": valuation_conviction,
        "valuation_bridge": valuation_bridge,
        "valuation_sensitivity": valuation_sensitivity,
        "probability_distribution": probability_distribution,
        "scenario_interpretation": scenario_interpretation,
        "valuation_key_assumptions": key_assumptions,
        "method_scenarios_text": format_method_scenarios_text(dcf, pe_comps, ev_ebitda),
        "valuation_available": True,
        "inputs": {
            "shares_outstanding": shares_outstanding,
            "current_fcf": original_fcf,  # Report original FCF
            "current_fcf_for_valuation": current_fcf_for_valuation,  # Show normalized if different
            "operating_cash_flow": operating_cf,
            "capex": capex,
            "net_debt": net_debt,
            "eps": eps,
            "ebitda": ebitda,
            "fcf_estimated": fcf_estimated,
            "ev_ebitda_multiple_defaulted": ebitda_available and ev_multiple_defaulted,
            "pe_multiple_defaulted": pe_available and pe_multiple_defaulted,
            "analyst_price_targets": analyst_price_targets,
            "fcf_normalization": fcf_normalization_note,  # Include normalization details
            "is_high_growth": is_high_growth,
            "projection_years": projection_years,
            "implied_growth_rate": implied_growth,
            "market_risk_premium": market_risk_premium,
            "market_risk_premium_source": market_risk_premium_source,
        },
    }
    if warnings:
        result["warnings"] = warnings
    return result


def calculate_valuation_summary(
    dcf: Dict[str, Optional[float]],
    pe_comps: Dict[str, Optional[float]],
    ev_ebitda: Dict[str, Optional[float]],
    method_weights: Optional[Dict[str, float]] = None,
    scenario_weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Compute valuation table figures deterministically from method scenario values."""
    method_weights = method_weights or DEFAULT_METHOD_WEIGHTS
    scenario_weights = scenario_weights or DEFAULT_SCENARIO_WEIGHTS
    methods = {
        "DCF": dcf,
        "P/E Comps": pe_comps,
        "EV/EBITDA": ev_ebitda,
    }

    scenario_names = ("bear", "base", "bull")
    rows = []
    for method_name, scenarios in methods.items():
        values = {
            scenario: (float(scenarios[scenario]) if scenarios.get(scenario) is not None else None)
            for scenario in scenario_names
        }
        present = [scenario for scenario in scenario_names if values[scenario] is not None]
        if not present:
            # Method left out entirely
            continue

        # A single scenario can be None (T-231: a bear DCF that does not cover
        # net debt). Re-weighting the other scenarios would pass a partial
        # blend off as the full one, so the implied value needs all three.
        implied_value = (
            sum(values[s] * float(scenario_weights[s]) for s in scenario_names)
            if len(present) == len(scenario_names)
            else None
        )
        rows.append({
            "method": method_name,
            **values,
            "weight": float(method_weights[method_name]),
            "implied_value": implied_value,
        })

    total_weight = sum(row["weight"] for row in rows)

    def _blend(key: str) -> Optional[float]:
        # A scenario is blended only when every weighted method has a real
        # value in it. Blending the floor (DCF $1.00, EV/EBITDA $0.01) faked
        # a value; re-weighting over the rest could put the bear above the
        # base (P/E alone vs P/E + a low EV/EBITDA). So it is n/a instead.
        # Methods dropped for the base case already have weight 0 here.
        weighted = [row for row in rows if row["weight"] > 0]
        if any(row[key] is None for row in weighted):
            return None
        return sum(row[key] * row["weight"] for row in weighted)

    weighted_avg = {
        "bear": _blend("bear"),
        "base": _blend("base"),
        "bull": _blend("bull"),
        "weight": total_weight,
        "implied_value": _blend("implied_value"),
    }

    return {
        "method_weights": method_weights,
        "scenario_weights": scenario_weights,
        "rows": rows,
        "weighted_avg": weighted_avg,
    }


@tool
def calculate_valuation_summary_table(
    dcf_bear: Annotated[Optional[float], "DCF bear-case fair value per share, or null if the method was left out"],
    dcf_base: Annotated[Optional[float], "DCF base-case fair value per share, or null if the method was left out"],
    dcf_bull: Annotated[Optional[float], "DCF bull-case fair value per share, or null if the method was left out"],
    pe_comps_bear: Annotated[Optional[float], "P/E comps bear-case fair value per share, or null if the method was left out"],
    pe_comps_base: Annotated[Optional[float], "P/E comps base-case fair value per share, or null if the method was left out"],
    pe_comps_bull: Annotated[Optional[float], "P/E comps bull-case fair value per share, or null if the method was left out"],
    ev_ebitda_bear: Annotated[Optional[float], "EV/EBITDA bear-case fair value per share, or null if the method was left out"],
    ev_ebitda_base: Annotated[Optional[float], "EV/EBITDA base-case fair value per share, or null if the method was left out"],
    ev_ebitda_bull: Annotated[Optional[float], "EV/EBITDA bull-case fair value per share, or null if the method was left out"],
) -> str:
    """
    Deterministically compute the valuation summary table.

    Fixed method weights:
    - DCF: 40%
    - P/E Comps: 30%
    - EV/EBITDA: 30%

    Fixed scenario weights for each method's implied value:
    - Bear: 25%
    - Base: 50%
    - Bull: 25%
    """
    result = calculate_valuation_summary(
        dcf={"bear": dcf_bear, "base": dcf_base, "bull": dcf_bull},
        pe_comps={"bear": pe_comps_bear, "base": pe_comps_base, "bull": pe_comps_bull},
        ev_ebitda={"bear": ev_ebitda_bear, "base": ev_ebitda_base, "bull": ev_ebitda_bull},
    )
    return json.dumps(result, indent=2)


@tool
def get_growth_estimates(
    ticker: Annotated[str, "ticker symbol"],
    curr_date: Annotated[Optional[str], "current date you are trading at, yyyy-mm-dd"] = None,
) -> str:
    """
    Retrieve analyst consensus growth estimates for revenue, earnings, and other key metrics.
    Includes historical growth rates and forward projections.
    
    Args:
        ticker (str): Ticker symbol of the company
        curr_date (str): Current date you are trading at, yyyy-mm-dd (optional)
    
    Returns:
        str: JSON containing growth estimates and historical growth rates
    """
    require_info_service()
    
    # Get fundamental data and financial statements
    # /api/data/fundamentals always wraps the yfinance fields as
    # {"ticker", "date", "fundamentals": {...}} (even on error), so read from the
    # inner dict like the other valuation tools; reading the top level found no
    # SharesOutstanding, Beta, RevenueTTM, etc. for any ticker.
    fundamentals_payload = _json_loads_maybe(get_fundamentals_via_service(ticker))
    fundamentals = fundamentals_payload.get("fundamentals") or {}
    if not isinstance(fundamentals, dict):
        fundamentals = {}
    try:
        income_data = _get_statements(ticker, "income_statement", "annual")
    except StatementsUnavailable:
        return _statements_outage_json(ticker)

    # Extract analyst growth estimates from fundamentals
    revenue_growth_next_year = _first_numeric(fundamentals, "RevenueGrowthNextYear", "QuarterlyRevenueGrowthYOY")
    revenue_growth_next_5y = _first_numeric(fundamentals, "RevenueGrowth5Y", "RevenueGrowthNext5Y")
    earnings_growth_next_year = _first_numeric(fundamentals, "EarningsGrowthNextYear", "QuarterlyEarningsGrowthYOY")
    earnings_growth_next_5y = _first_numeric(fundamentals, "EarningsGrowth5Y", "EarningsGrowthNext5Y", "EPSGrowth5Y")
    
    # Calculate historical growth rates from income statements
    annual_reports = []
    if income_data is not None:
        annual_reports = _statement_reports(income_data, "income_statement", "annualReports")
    
    # Revenue CAGR calculations
    revenue_cagr_3y = None
    revenue_cagr_5y = None
    if len(annual_reports) >= 4:
        revenue_cagr_3y = _cagr(annual_reports[:4], "totalRevenue")
    if len(annual_reports) >= 6:
        revenue_cagr_5y = _cagr(annual_reports[:6], "totalRevenue")
    
    # Earnings CAGR calculations
    earnings_cagr_3y = None
    earnings_cagr_5y = None
    if len(annual_reports) >= 4:
        earnings_cagr_3y = _cagr(annual_reports[:4], "netIncome")
    if len(annual_reports) >= 6:
        earnings_cagr_5y = _cagr(annual_reports[:6], "netIncome")
    
    # Format percentages
    def format_pct(value: Optional[float]) -> Optional[str]:
        if value is None:
            return None
        return f"{value * 100:.2f}%"
    
    result = {
        "ticker": ticker.upper(),
        "growth_estimates": {
            "revenue_growth_next_year": format_pct(revenue_growth_next_year) or "Not available",
            "revenue_growth_next_5y": format_pct(revenue_growth_next_5y) or "Not available",
            "earnings_growth_next_year": format_pct(earnings_growth_next_year) or "Not available",
            "earnings_growth_next_5y": format_pct(earnings_growth_next_5y) or "Not available",
        },
        "historical_growth": {
            "revenue_cagr_3y": format_pct(revenue_cagr_3y) or "Not available",
            "revenue_cagr_5y": format_pct(revenue_cagr_5y) or "Not available",
            "earnings_cagr_3y": format_pct(earnings_cagr_3y) or "Not available",
            "earnings_cagr_5y": format_pct(earnings_cagr_5y) or "Not available",
        },
        "raw_values": {
            "revenue_growth_next_year": revenue_growth_next_year,
            "revenue_growth_next_5y": revenue_growth_next_5y,
            "earnings_growth_next_year": earnings_growth_next_year,
            "earnings_growth_next_5y": earnings_growth_next_5y,
            "revenue_cagr_3y": revenue_cagr_3y,
            "revenue_cagr_5y": revenue_cagr_5y,
            "earnings_cagr_3y": earnings_cagr_3y,
            "earnings_cagr_5y": earnings_cagr_5y,
        },
    }
    
    return json.dumps(result, indent=2)


@tool
def get_wacc_inputs(
    ticker: Annotated[str, "ticker symbol"],
    curr_date: Annotated[Optional[str], "current date you are trading at, yyyy-mm-dd"] = None,
) -> str:
    """
    Retrieve inputs needed for WACC (Weighted Average Cost of Capital) calculation:
    - Beta (systematic risk)
    - Risk-free rate (10-year Treasury yield)
    - Market risk premium
    - Cost of debt
    - Debt-to-equity ratio
    
    Args:
        ticker (str): Ticker symbol of the company
        curr_date (str): Current date you are trading at, yyyy-mm-dd (optional)
    
    Returns:
        str: JSON containing WACC calculation inputs and calculated WACC
    """
    require_info_service()
    
    # Get fundamental data and financial statements
    # /api/data/fundamentals always wraps the yfinance fields as
    # {"ticker", "date", "fundamentals": {...}} (even on error), so read from the
    # inner dict like the other valuation tools; reading the top level found no
    # SharesOutstanding, Beta, RevenueTTM, etc. for any ticker.
    fundamentals_payload = _json_loads_maybe(get_fundamentals_via_service(ticker))
    fundamentals = fundamentals_payload.get("fundamentals") or {}
    if not isinstance(fundamentals, dict):
        fundamentals = {}
    try:
        balance_sheet_data = _get_statements_both_freqs(ticker, "balance_sheet")
        income_data = _get_statements(ticker, "income_statement", "annual")
    except StatementsUnavailable:
        return _statements_outage_json(ticker)

    # Extract beta from fundamentals
    beta = _first_numeric(fundamentals, "Beta", "beta")
    beta_estimated = beta is None
    if beta_estimated:
        beta = 1.0  # Market beta; flagged ESTIMATED in warnings below
    
    # Extract market cap
    market_cap = _first_numeric(fundamentals, "MarketCapitalization", "marketCap")
    
    # Extract tax rate from income statement
    tax_rate = None
    if income_data is not None:
        annual_reports = _statement_reports(income_data, "income_statement", "annualReports")
        if annual_reports:
            latest = annual_reports[0]
            income_before_tax = _safe_float(latest.get("incomeBeforeTax"))
            income_tax = _safe_float(latest.get("incomeTaxExpense"))
            if income_before_tax and income_tax and income_before_tax > 0:
                tax_rate = income_tax / income_before_tax
    
    if tax_rate is None:
        tax_rate = 0.21  # Default US corporate tax rate
    
    # Calculate debt metrics from balance sheet
    total_debt = None
    cash = None
    net_debt = None
    bs_annual: list[Dict[str, Any]] = []
    bs_quarterly: list[Dict[str, Any]] = []
    
    if balance_sheet_data is not None:
        bs_annual = _statement_reports(balance_sheet_data, "balance_sheet", "annualReports")
        bs_quarterly = _statement_reports(balance_sheet_data, "balance_sheet", "quarterlyReports")
        bs_reports = bs_annual or bs_quarterly
        
        if bs_reports:
            total_debt = _latest_numeric(
                bs_reports,
                "totalDebt",
                "longTermDebtAndCapitalLeaseObligation",
                "longTermDebt"
            )
            cash = _latest_numeric(
                bs_reports,
                "cashAndCashEquivalents",
                "cashCashEquivalentsAndShortTermInvestments"
            )
    
    # Missing debt or cash used to become 0 here, so a company with no balance
    # sheet showed "net_debt: 0.0" and a WACC with no debt weight, stated as
    # fact. Same rule as calculate_multi_method_valuation_data (T-136): fall
    # back to EV - market cap via _net_debt, and if that is unknown too, give
    # no WACC rather than a guessed one.
    debt_estimated = False
    if total_debt is not None and cash is not None:
        net_debt = total_debt - cash
    else:
        net_debt = _net_debt(fundamentals, bs_annual, bs_quarterly)
        if net_debt is not None and total_debt is None:
            # EV - market cap is a floor on gross debt, only good as an estimate.
            total_debt = max(net_debt, 0.0)
            debt_estimated = True
    
    # Calculate cost of debt from income statement
    cost_of_debt = None
    if income_data is not None:
        annual_reports = _statement_reports(income_data, "income_statement", "annualReports")
        if annual_reports:
            interest_expense = _latest_numeric(annual_reports, "interestExpense", "interestAndDebtExpense")
            if interest_expense and total_debt and total_debt > 0:
                cost_of_debt = interest_expense / total_debt
    
    if cost_of_debt is None:
        cost_of_debt = 0.05  # Default 5% cost of debt
    
    # Fetch current market rates dynamically
    risk_free_rate, risk_free_label, market_risk_premium, market_risk_premium_source = _get_market_rates_with_sources()
    
    # Calculate cost of equity using CAPM: Re = Rf + Beta * (Rm - Rf)
    cost_of_equity = risk_free_rate + (beta * market_risk_premium)
    
    # Calculate WACC: (E/V * Re) + (D/V * Rd * (1-Tc))
    wacc = None
    debt_to_equity = None
    
    if market_cap and market_cap > 0 and net_debt is not None:
        total_value = market_cap + net_debt
        if total_value > 0:
            equity_weight = market_cap / total_value
            debt_weight = net_debt / total_value
            
            wacc = (equity_weight * cost_of_equity) + (debt_weight * cost_of_debt * (1 - tax_rate))
            
            if total_debt is not None and total_debt > 0 and market_cap > 0:
                debt_to_equity = total_debt / market_cap
    
    result = {
        "ticker": ticker.upper(),
        "wacc_inputs": {
            "beta": round(beta, 3) if beta else None,
            "risk_free_rate": f"{risk_free_rate * 100:.2f}%",
            "risk_free_rate_source": risk_free_label or "FRED",
            "market_risk_premium": f"{market_risk_premium * 100:.2f}%",
            "market_risk_premium_source": market_risk_premium_source,
            "cost_of_debt": f"{cost_of_debt * 100:.2f}%" if cost_of_debt else None,
            "tax_rate": f"{tax_rate * 100:.2f}%" if tax_rate else None,
            "cost_of_equity": f"{cost_of_equity * 100:.2f}%",
            "market_cap": market_cap,
            "total_debt": total_debt,
            "net_debt": net_debt,
            "debt_to_equity": round(debt_to_equity, 3) if debt_to_equity else None,
        },
        "calculated_wacc": (
            f"{wacc * 100:.2f}%" if wacc
            else "Unable to calculate (net debt unknown)" if net_debt is None
            else "Unable to calculate (missing market cap)"
        ),
        "raw_values": {
            "beta": beta,
            "risk_free_rate": risk_free_rate,
            "market_risk_premium": market_risk_premium,
            "cost_of_debt": cost_of_debt,
            "tax_rate": tax_rate,
            "cost_of_equity": cost_of_equity,
            "wacc": wacc,
            "debt_to_equity": debt_to_equity,
        },
    }
    # The agent reads this JSON directly, so assumed inputs must be called out
    # here rather than only in the source fields.
    warnings = _rate_warnings(risk_free_label, risk_free_rate, market_risk_premium_source, market_risk_premium)
    if beta_estimated:
        warnings.append(
            "⚠️ ESTIMATED Beta: no Beta reported; cost of equity assumes a default beta of 1.0."
        )
    if net_debt is None:
        warnings.append(
            "⚠️ UNKNOWN debt: no balance-sheet total debt and cash, and no "
            "EnterpriseValue/MarketCapitalization reported; net debt is unknown, so WACC "
            "was not calculated."
        )
    elif debt_estimated:
        warnings.append(
            "⚠️ ESTIMATED debt: no total debt on the balance sheet; total_debt and the WACC "
            "debt weight use net debt from EnterpriseValue - MarketCapitalization as a lower bound."
        )
    if warnings:
        result["warnings"] = warnings

    return json.dumps(result, indent=2)


# yfinance (backend/data_layer/vendors/y_finance.py) spells these
# "operatingCashFlow" / "capitalExpenditure". get_dcf_inputs used to read only the
# Alpha Vantage spellings, so with yfinance data it silently lost op CF, capex and
# the whole FCF history. The old spellings stay as a second choice.
_OPERATING_CF_KEYS = ("operatingCashFlow", "operatingCashflow")
_CAPEX_KEYS = ("capitalExpenditure", "capitalExpenditures")


def _sum_latest_any(reports: list, keys: tuple, count: int = 4) -> Optional[float]:
    for key in keys:
        total = _sum_latest(reports, key, count=count)
        if total is not None:
            return total
    return None


def _derive_current_fcf(annual: list, quarterly: list) -> tuple:
    """Current FCF from reported cash-flow data only, as (fcf, source).

    calculate_multi_method_valuation_data and get_dcf_inputs used to each carry
    their own copy of these steps; the valuation copy read only the yfinance
    spellings, so with Alpha Vantage cash flow (operatingCashflow /
    capitalExpenditures, no freeCashFlow row) it found no FCF while
    get_dcf_inputs did, and the analyst saw two different FCFs (T-200).
    Each caller keeps its own estimate/refusal for when this returns (None, None).
    """
    fcf = _latest_numeric(annual, "freeCashFlow")
    if fcf is not None:
        return fcf, "annual_fcf"
    # Only the newest annual report, and only when it has both figures: a
    # missing capex treated as 0 made FCF equal all of operating cash flow and
    # inflated the DCF ~4.5x (T-199), and mixing op CF from one year with capex
    # from another would be a guess.
    if annual:
        op_cf = _first_numeric(annual[0], *_OPERATING_CF_KEYS)
        capex = _first_numeric(annual[0], *_CAPEX_KEYS)
        if op_cf is not None and capex is not None:
            return op_cf - abs(capex), "annual_op_cf_minus_capex"
    fcf = _sum_latest(quarterly, "freeCashFlow", count=4)
    if fcf is not None:
        return fcf, "quarterly_fcf_ttm"
    op_cf = _sum_latest_any(quarterly, _OPERATING_CF_KEYS)
    capex = _sum_latest_any(quarterly, _CAPEX_KEYS)
    if op_cf is not None and capex is not None:
        return op_cf - abs(capex), "quarterly_op_cf_minus_capex_ttm"
    return None, None


# get_dcf_inputs has always reported these names in fcf_data_source.
_DCF_FCF_SOURCE_NAMES = {
    "annual_fcf": "annual_freeCashFlow",
    "annual_op_cf_minus_capex": "annual_operating_cf_minus_capex",
    "quarterly_fcf_ttm": "quarterly_fcf_ttm",
    "quarterly_op_cf_minus_capex_ttm": "quarterly_operating_cf_minus_capex_ttm",
}


@tool
def get_dcf_inputs(
    ticker: Annotated[str, "ticker symbol"],
    curr_date: Annotated[Optional[str], "current date you are trading at, yyyy-mm-dd"] = None,
) -> str:
    """
    Retrieve all inputs needed for DCF (Discounted Cash Flow) valuation with enhanced
    negative cash flow handling:
    
    - Free cash flow (historical and projected)
    - Growth rates and growth stage detection
    - Terminal growth rate
    - WACC (Weighted Average Cost of Capital)
    - Shares outstanding
    - Negative FCF normalization (if applicable)
    - Reverse DCF implied growth rate
    
    The function automatically:
    1. Detects if company is in high-growth stage (uses 7-10 year projections)
    2. Normalizes negative FCF due to growth investments vs. operational issues
    3. Calculates market-implied growth rate from current stock price
    4. Handles negative cash flows by discounting them appropriately
    
    Args:
        ticker (str): Ticker symbol of the company
        curr_date (str): Current date you are trading at, yyyy-mm-dd (optional)
    
    Returns:
        str: JSON containing comprehensive DCF model inputs with negative FCF context
    """
    require_info_service()
    
    # Get all necessary financial data
    # /api/data/fundamentals always wraps the yfinance fields as
    # {"ticker", "date", "fundamentals": {...}} (even on error), so read from the
    # inner dict like the other valuation tools; reading the top level found no
    # SharesOutstanding, Beta, RevenueTTM, etc. for any ticker.
    fundamentals_payload = _json_loads_maybe(get_fundamentals_via_service(ticker))
    fundamentals = fundamentals_payload.get("fundamentals") or {}
    if not isinstance(fundamentals, dict):
        fundamentals = {}
    try:
        cashflow_data = _get_statements(ticker, "cashflow", "annual")
        cashflow_quarterly = _get_statements(ticker, "cashflow", "quarterly")
        income_data = _get_statements(ticker, "income_statement", "annual")
        balance_sheet_data = _get_statements_both_freqs(ticker, "balance_sheet")
    except StatementsUnavailable:
        return _statements_outage_json(ticker)
    
    # Extract shares outstanding
    balance_sheet_annual = _statement_reports(balance_sheet_data, "balance_sheet", "annualReports") if balance_sheet_data else []
    balance_sheet_quarterly = _statement_reports(balance_sheet_data, "balance_sheet", "quarterlyReports") if balance_sheet_data else []
    shares_outstanding = _first_numeric(fundamentals, "SharesOutstanding", "sharesOutstanding")
    shares_outstanding_source = "fundamentals_SharesOutstanding"
    if shares_outstanding is None:
        # Same balance-sheet fallback as calculate_multi_method_valuation_data,
        # so both tools agree on the share count; the gate below still applies.
        shares_outstanding = _latest_numeric(
            balance_sheet_quarterly or balance_sheet_annual, "shareIssued", "ordinarySharesNumber"
        )
        shares_outstanding_source = "balance_sheet_shareIssued_or_ordinarySharesNumber"
    # Same gate as calculate_multi_method_valuation_data: a count above the
    # plausibility ceiling is a dollar figure misread as shares, and the analyst
    # would otherwise divide equity value by it. Hand back no count plus the
    # reason rather than a number that looks usable.
    shares_outstanding_note = None
    if (
        shares_outstanding is None
        or shares_outstanding <= 0
        or shares_outstanding > _MAX_PLAUSIBLE_SHARES_OUTSTANDING
    ):
        shares_outstanding_note = (
            f"shares_outstanding could not be reliably resolved (got: {shares_outstanding}); "
            "per-share DCF value must not be computed"
        )
        logger.warning("[%s] get_dcf_inputs: %s", ticker, shares_outstanding_note)
        shares_outstanding = None
    
    # Calculate net debt
    net_debt = _net_debt(fundamentals, balance_sheet_annual, balance_sheet_quarterly)
    
    # Get cashflow data
    cf_reports = []
    cf_quarterly_reports = []
    if cashflow_data is not None:
        cf_reports = _statement_reports(cashflow_data, "cashflow", "annualReports")
    if cashflow_quarterly is not None:
        cf_quarterly_reports = _statement_reports(cashflow_quarterly, "cashflow", "quarterlyReports")
    
    # Calculate current FCF with comprehensive fallback logic
    current_fcf = None
    operating_cf = None
    capex = None
    historical_fcf = []
    fcf_data_source = []
    
    # Tries 1-4: reported data, shared with calculate_multi_method_valuation_data
    current_fcf, fcf_source = _derive_current_fcf(cf_reports, cf_quarterly_reports)
    if fcf_source is not None:
        fcf_data_source.append(_DCF_FCF_SOURCE_NAMES[fcf_source])
    
    # Try 5: Estimate from revenue and profit margin
    if current_fcf is None:
        revenue_ttm = _first_numeric(fundamentals, "RevenueTTM")
        profit_margin = _first_numeric(fundamentals, "ProfitMargin")
        if revenue_ttm and profit_margin:
            current_fcf = revenue_ttm * profit_margin * 0.9  # 90% conversion to FCF
            fcf_data_source.append("estimated_from_revenue_and_margin")
    
    # Extract operating CF and CapEx for analysis (if not already set)
    if operating_cf is None and cf_reports:
        operating_cf = _first_numeric(cf_reports[0], *_OPERATING_CF_KEYS)
    if capex is None and cf_reports:
        capex = _first_numeric(cf_reports[0], *_CAPEX_KEYS)
    
    # Calculate historical FCF for last 3-5 years
    if cf_reports:
        for report in cf_reports[:5]:
            op_cf = _first_numeric(report, *_OPERATING_CF_KEYS)
            cx = _first_numeric(report, *_CAPEX_KEYS)
            if op_cf is not None and cx is not None:
                fcf = op_cf - abs(cx)
                historical_fcf.append({
                    "year": report.get("fiscalDateEnding"),
                    "operating_cf": op_cf,
                    "capex": abs(cx),
                    "fcf": fcf
                })
    
    # Get revenue for normalization
    revenue = None
    revenue_growth = None
    if income_data is not None:
        income_reports = _statement_reports(income_data, "income_statement", "annualReports")
        if income_reports:
            revenue = _safe_float(income_reports[0].get("totalRevenue"))
            # Calculate revenue growth
            if len(income_reports) >= 2:
                prev_revenue = _safe_float(income_reports[1].get("totalRevenue"))
                if revenue and prev_revenue and prev_revenue > 0:
                    revenue_growth = (revenue - prev_revenue) / prev_revenue
    
    # Calculate historical revenue CAGR
    revenue_cagr_3y = None
    if income_data is not None:
        income_reports = _statement_reports(income_data, "income_statement", "annualReports")
        if len(income_reports) >= 4:
            revenue_cagr_3y = _cagr(income_reports[:4], "totalRevenue")
    
    # Detect growth stage
    is_high_growth = False
    projection_years = 5
    if current_fcf is not None and operating_cf is not None:
        is_high_growth, projection_years = _detect_growth_stage(
            revenue_growth, revenue_cagr_3y, current_fcf, operating_cf
        )
    
    # Normalize FCF if negative
    normalized_fcf = current_fcf
    normalization_note = None
    if current_fcf is not None and current_fcf < 0 and revenue:
        normalized_fcf, normalization_note = _normalize_fcf_for_growth_stage(
            current_fcf, operating_cf or 0, abs(capex) if capex else 0, revenue, is_high_growth
        )
    
    # Calculate FCF growth rate from historical data
    fcf_growth_rate = None
    growth_data_source = []
    if len(historical_fcf) >= 3:
        fcf_values = [item["fcf"] for item in historical_fcf if item["fcf"] > 0]
        if len(fcf_values) >= 2:
            # _cagr expects newest-first reports (like income_reports) and
            # reverses internally; pre-reversing here turned growth into decline.
            fcf_growth_rate = _cagr([{"fcf": v} for v in fcf_values], "fcf")
    if fcf_growth_rate is not None:
        growth_data_source.append("historical_fcf_cagr")

    # Revenue growth is only a stand-in for FCF growth, so it is labelled as a
    # fallback; the source is recorded at the point of choice because labelling
    # it afterwards made a one-year revenue number look like an FCF CAGR.
    elif revenue_cagr_3y is not None:
        fcf_growth_rate = revenue_cagr_3y
        growth_data_source.extend(["revenue_cagr_3y", "FALLBACK_ESTIMATE"])
    elif revenue_growth is not None:
        fcf_growth_rate = revenue_growth
        growth_data_source.extend(["revenue_growth", "FALLBACK_ESTIMATE"])
    else:
        fcf_growth_rate = 0.10 if is_high_growth else 0.05
        growth_data_source.append("FALLBACK_ESTIMATE")
    
    # Terminal growth - use GDP estimate (this is a reasonable economic assumption)
    terminal_growth_rate = 0.025  # Long-term GDP growth estimate
    
    # WACC calculation - simplified, should use get_wacc_inputs for full calculation
    wacc = 0.10  # Default 10% WACC
    wacc_data_source = ["SIMPLIFIED_ESTIMATE"]
    risk_free_rate_source = None
    market_risk_premium_source = None
    wacc_warnings = []
    beta = _first_numeric(fundamentals, "Beta", "beta")
    if beta:
        # Same helpers as get_wacc_inputs: this used to hard-code 4.5% / 7.5%,
        # which disagreed with the 5.5% premium everywhere else and hid the
        # fact that both numbers were guesses.
        risk_free_rate, risk_free_label, market_risk_premium, market_risk_premium_source = _get_market_rates_with_sources()
        risk_free_rate_source = risk_free_label or "FRED"
        wacc = risk_free_rate + (beta * market_risk_premium)
        wacc_data_source = [
            "beta_based_calculation",
            f"risk_free_rate: {risk_free_rate_source}",
            f"market_risk_premium: {market_risk_premium_source}",
        ]
        wacc_warnings = _rate_warnings(risk_free_label, risk_free_rate, market_risk_premium_source, market_risk_premium)
    
    result = {
        "ticker": ticker.upper(),
        "dcf_inputs": {
            "current_fcf": current_fcf,
            "normalized_fcf": normalized_fcf if normalized_fcf != current_fcf else None,
            "fcf_growth_rate": fcf_growth_rate,
            "projection_years": projection_years,
            "terminal_growth_rate": terminal_growth_rate,
            "wacc": wacc,
            "shares_outstanding": shares_outstanding,
            "net_debt": net_debt,
        },
        "growth_analysis": {
            "is_high_growth": is_high_growth,
            "revenue_growth_yoy": revenue_growth,
            "revenue_cagr_3y": revenue_cagr_3y,
            "fcf_growth_rate": fcf_growth_rate,
            "recommended_projection_years": projection_years,
        },
        "fcf_analysis": {
            "operating_cashflow": operating_cf,
            "capex": abs(capex) if capex else None,
            "free_cashflow": current_fcf,
            "is_negative": current_fcf < 0 if current_fcf is not None else None,
            "normalization_applied": normalization_note,
        },
        "historical_fcf": historical_fcf[:5],
        "formatted_values": {
            "current_fcf": f"${current_fcf:,.0f}" if current_fcf else "Not available",
            "normalized_fcf": f"${normalized_fcf:,.0f}" if normalized_fcf and normalized_fcf != current_fcf else None,
            "fcf_growth_rate": f"{fcf_growth_rate * 100:.2f}%" if fcf_growth_rate else "Not available",
            "terminal_growth_rate": f"{terminal_growth_rate * 100:.2f}%",
            "wacc": f"{wacc * 100:.2f}%",
            "net_debt": f"${net_debt:,.0f}" if net_debt else "Not available",
        },
        "data_sources": {
            "current_fcf": fcf_data_source if fcf_data_source else ["NOT_AVAILABLE"],
            "fcf_growth_rate": growth_data_source,
            "shares_outstanding": ["NOT_AVAILABLE"] if shares_outstanding is None else [shares_outstanding_source],
            "shares_outstanding_note": shares_outstanding_note,
            "wacc": wacc_data_source,
            "risk_free_rate_source": risk_free_rate_source,
            "market_risk_premium_source": market_risk_premium_source,
            "note": "FALLBACK_ESTIMATE or estimated values indicate missing data - analyst must explicitly state this limitation"
        },
    }
    # The agent reads this JSON directly, so assumed rates must be called out
    # here rather than only in the source fields.
    if wacc_warnings:
        result["warnings"] = wacc_warnings

    return json.dumps(result, indent=2)


@tool
def calculate_multi_method_valuation(
    ticker: Annotated[str, "ticker symbol"],
    curr_date: Annotated[Optional[str], "current date you are trading at, yyyy-mm-dd"] = None,
) -> str:
    """
    Deterministically calculate DCF, P/E comps, and EV/EBITDA scenario values for a ticker.

    This is the authoritative tool for valuation method outputs used in the report.
    """
    require_info_service()
    ticker_upper = ticker.upper()
    fundamentals_payload = _json_loads_maybe(get_fundamentals_via_service(ticker_upper))
    fundamentals = fundamentals_payload.get("fundamentals") or {}
    quote = get_quote(ticker_upper) or {}
    # No fallback to AnalystTargetPrice: a target is where analysts think the
    # price is going, not where it is, so using it would quietly fake the discount.
    current_price = _safe_float(quote.get("current_price"))
    if current_price is None or current_price <= 0:
        return json.dumps({"ticker": ticker_upper, "error": "Unable to determine current price for valuation"}, indent=2)

    try:
        statements_payload = _get_statements_both_freqs(ticker_upper, "all") or {}
    except StatementsUnavailable:
        # Refuse rather than value the company from revenue x margin guesses.
        return json.dumps(
            _valuation_unavailable(ticker_upper, current_price, STATEMENTS_OUTAGE_REASON), indent=2
        )
    # Unlike a statements outage, still value: the company's own multiples are real
    # data. But a quiet {} moved one base case from above the price to below it
    # with no note, so the result must say the analyst targets are missing.
    analyst_data_unavailable = False
    try:
        recommendations = get_analyst_recommendations(ticker_upper, raise_on_outage=True) or {}
    except AnalystDataUnavailable:
        recommendations = {}
        analyst_data_unavailable = True

    result = calculate_multi_method_valuation_data(
        ticker=ticker_upper,
        current_price=current_price,
        fundamentals=fundamentals if isinstance(fundamentals, dict) else {},
        statements_payload=statements_payload if isinstance(statements_payload, dict) else {},
        analyst_recommendations=recommendations if isinstance(recommendations, dict) else {},
        analyst_data_unavailable=analyst_data_unavailable,
    )
    return json.dumps(result, indent=2)

# Made with Bob
