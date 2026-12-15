"""Valuation helpers: peers. Re-exported by valuation_tools."""

from typing import Annotated, Optional, Dict, Any
import json
import logging
from pathlib import Path
from statistics import pstdev
import requests
from langchain_core.tools import tool
from ....datasources.info_service_client import (
    fundamentals_timeout,
    get_fundamentals as get_fundamentals_via_service,
    require_info_service,
)
from .statements import (
    _clamp,
    _first_numeric,
    _json_loads_maybe,
    _safe_float,
)
from .common import (
    DEFAULT_SCENARIO_WEIGHTS,
    _valuation_unavailable,
    format_method_scenarios_text,
)
from .rates import (
    _get_market_rates_with_sources,
    _rate_warnings,
)
from .scoring import (
    _deterministic_score,
)

logger = logging.getLogger(__name__)

# Peer search fetches candidates one at a time. Healthcare alone has ~125
# same-sector stocks in stocks.json, so with no limit a healthy run sent ~250
# Yahoo calls and a stalled data service (90 s timeout each) held a paid
# valuation for ~3 hours. These bound the worst case to about a minute.
_MAX_PEER_FETCHES = 20
# Same number of peers the selection below keeps; once we have that many
# usable ones, more fetches cannot change the answer much.
_TARGET_PEER_COUNT = 3
# Three failures in a row means the service is down or rate-limiting, not that
# one ticker is delisted; going on would only burn timeouts.
_MAX_CONSECUTIVE_PEER_FAILURES = 3
_PEER_FETCH_TIMEOUT_SECONDS = 15
_MIN_VALID_PEER_METRICS = 2


_STOCKS_JSON_RELATIVE = Path("frontend") / "public" / "stocks.json"


def _find_stocks_json_path() -> Path:
    # T-162 moved this module one folder deeper and a fixed parents[N] silently
    # pointed into ai_engine/, leaving every valuation with no peers. Walk up
    # instead: first a folder that holds the stocks list, then the repo root
    # (pyproject.toml; the backend image copies it to /app next to ai_engine/).
    here = Path(__file__).resolve()
    for folder in here.parents:
        if (folder / _STOCKS_JSON_RELATIVE).is_file():
            return folder / _STOCKS_JSON_RELATIVE
    for folder in here.parents:
        if (folder / "pyproject.toml").is_file():
            return folder / _STOCKS_JSON_RELATIVE
    return here.parents[-1] / _STOCKS_JSON_RELATIVE


_STOCKS_JSON_PATH = _find_stocks_json_path()
_EXCLUDED_TICKER_SUFFIXES = (
    "-USD",
    "-USDT",
    "-WT",
    "-W",
    "-WS",
    "-U",
    "-UN",
    "-RT",
    "-R",
    "-P",
)
_EXCLUDED_NAME_KEYWORDS = (
    " ETF",
    " ETN",
    " FUND",
    " TRUST",
    " WARRANT",
    " PFD",
    " PREFERRED",
    " INCOME SHARES",
)

_INDEX_ETF_NAME_KEYWORDS = (
    " ETF",
    " ETN",
    " INDEX",
    " INDEX FUND",
    " TRUST",
    " FUND",
    " SPDR",
    " ISHARES",
    " VANGUARD",
    " INVESCO",
    " PROSHARES",
    " DIREXION",
)


def _load_stocks_universe() -> list[Dict[str, Any]]:
    # Loud on failure: a missing list used to look exactly like "no peers in
    # this industry", which hid the T-162 path bug for days.
    try:
        payload = json.loads(_STOCKS_JSON_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Peer universe unavailable: cannot read %s (%s)", _STOCKS_JSON_PATH, exc)
        return []
    if not isinstance(payload, list) or not payload:
        logger.warning("Peer universe unavailable: %s is empty or not a list", _STOCKS_JSON_PATH)
        return []
    return payload


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _normalize_upper(value: Any) -> str:
    return _normalize_text(value).upper()


def _is_candidate_ticker_allowed(ticker: str, name: str) -> bool:
    ticker_upper = _normalize_upper(ticker)
    name_upper = _normalize_upper(name)
    if not ticker_upper:
        return False
    if any(ticker_upper.endswith(suffix) for suffix in _EXCLUDED_TICKER_SUFFIXES):
        return False
    if ticker_upper.count("-") >= 1:
        return False
    if any(keyword in name_upper for keyword in _EXCLUDED_NAME_KEYWORDS):
        return False
    return True


def _extract_company_profile(fundamentals_payload: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(fundamentals_payload, dict):
        return {}
    for key in ("company_info", "company", "profile", "overview"):
        value = fundamentals_payload.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _peer_metric_entry(
    ticker: str,
    name: str,
    sector: str,
    industry: str,
    fundamentals: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    trailing_pe = _first_numeric(fundamentals, "TrailingPE")
    forward_pe = _first_numeric(fundamentals, "ForwardPE")
    pe_ratio = forward_pe if forward_pe and forward_pe > 0 else trailing_pe
    ev_ebitda = _first_numeric(fundamentals, "EVToEBITDA")
    price_to_sales = _first_numeric(fundamentals, "PriceToSalesRatioTTM", "PriceToSalesTrailing12Months")
    growth = _first_numeric(
        fundamentals,
        "QuarterlyRevenueGrowthYOY",
        "QuarterlyEarningsGrowthYOY",
        "RevenueGrowthYOY",
        "EPSGrowthYOY",
    )
    margin = _first_numeric(
        fundamentals,
        "OperatingMarginTTM",
        "OperatingMargin",
        "ProfitMargin",
        "EBITDAMargin",
    )
    metrics = {
        "pe_ratio": pe_ratio,
        "ev_to_ebitda": ev_ebitda,
        "price_to_sales": price_to_sales,
        "growth": growth,
        "margin": margin,
    }
    valid_metric_count = sum(1 for value in metrics.values() if value is not None and value > 0)
    if valid_metric_count < 3:
        return None
    return {
        "ticker": _normalize_upper(ticker),
        "name": _normalize_text(name) or _normalize_upper(ticker),
        "sector": _normalize_text(sector),
        "industry": _normalize_text(industry),
        "metrics": metrics,
        "valid_metric_count": valid_metric_count,
    }


def _candidate_rank(
    candidate_sector: str,
    candidate_industry: str,
    target_sector: str,
    target_industry: str,
    valid_metric_count: int,
    geography_penalty: float = 1.0,
) -> tuple[int, int, float]:
    """
    Rank peer candidates for selection.
    
    Returns tuple for sorting (higher is better):
    - same_industry (1 or 0): Highest priority
    - same_sector (1 or 0): Second priority
    - adjusted_metric_count (float): Third priority, adjusted for geography
    """
    same_industry = int(
        bool(candidate_industry and target_industry and candidate_industry.casefold() == target_industry.casefold())
    )
    same_sector = int(
        bool(candidate_sector and target_sector and candidate_sector.casefold() == target_sector.casefold())
    )
    # Apply geography penalty to metric count for ranking
    adjusted_metric_count = valid_metric_count * geography_penalty
    return (same_industry, same_sector, adjusted_metric_count)


def _average_metric(entries: list[Dict[str, Any]], metric_name: str) -> Optional[float]:
    values = []
    for entry in entries:
        metric_value = _safe_float(((entry or {}).get("metrics") or {}).get(metric_name))
        if metric_value is not None and metric_value > 0:
            values.append(metric_value)
    if not values:
        return None
    return sum(values) / len(values)


_FUND_TYPE_KEYWORDS = ("ETF", "ETN", "INDEX", "MUTUALFUND", "MUTUAL FUND", "FUND")
_EQUITY_TYPE_KEYWORDS = ("EQUITY", "COMMON STOCK", "STOCK")
# The valuation payload nests the profile under company_info/profile, the
# analyst gate saw it under CompanyProfile/AssetProfile; look in all of them so
# both callers read the same type fields.
_PROFILE_KEYS = (
    "company_info",
    "company",
    "profile",
    "overview",
    "CompanyProfile",
    "companyProfile",
    "AssetProfile",
)


def _etf_profile(fundamentals: Dict[str, Any]) -> Dict[str, Any]:
    for key in _PROFILE_KEYS:
        value = fundamentals.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _is_index_or_etf(fundamentals: Dict[str, Any]) -> bool:
    """Shared ETF/index check for valuation and the SEC/fundamentals analysts.

    Yahoo's type fields win over the name: Northern Trust Corporation, Vornado
    Realty Trust and most REITs/banks named "... Trust" are QuoteType EQUITY,
    and the old name check (" TRUST", " FUND") turned them into ETFs, which
    dropped their SEC/fundamentals reports and gave them an index valuation.
    The name keywords are only a fallback when no type information exists.
    """
    if not isinstance(fundamentals, dict):
        return False
    profile = _etf_profile(fundamentals)
    candidates = [
        fundamentals.get("QuoteType"),
        fundamentals.get("AssetType"),
        fundamentals.get("SecurityType"),
        fundamentals.get("InstrumentType"),
        fundamentals.get("Category"),
        fundamentals.get("FundFamily"),
        profile.get("quoteType"),
        profile.get("assetType"),
        profile.get("securityType"),
        profile.get("instrumentType"),
        profile.get("category"),
    ]
    normalized_fields = " ".join(_normalize_upper(value) for value in candidates if value)
    if any(keyword in normalized_fields for keyword in _FUND_TYPE_KEYWORDS):
        return True
    if any(keyword in normalized_fields for keyword in _EQUITY_TYPE_KEYWORDS):
        return False

    name_candidates = [
        fundamentals.get("Name"),
        fundamentals.get("name"),
        profile.get("name"),
        profile.get("longName"),
        profile.get("shortName"),
    ]
    normalized_name = " ".join(_normalize_upper(value) for value in name_candidates if value)
    return any(keyword in normalized_name for keyword in _INDEX_ETF_NAME_KEYWORDS)


def _build_index_etf_valuation(
    *,
    ticker: str,
    current_price: float,
    fundamentals: Dict[str, Any],
    analyst_recommendations: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    analyst_recommendations = analyst_recommendations or {}
    profile = _extract_company_profile(fundamentals)
    name = (
        _normalize_text(fundamentals.get("Name"))
        or _normalize_text(profile.get("longName"))
        or _normalize_text(profile.get("shortName"))
        or ticker.upper()
    )
    quote_type = (
        _normalize_text(fundamentals.get("QuoteType"))
        or _normalize_text(fundamentals.get("AssetType"))
        or _normalize_text(profile.get("quoteType"))
        or "ETF/Index"
    )

    trailing_pe = _first_numeric(fundamentals, "TrailingPE")
    forward_pe = _first_numeric(fundamentals, "ForwardPE")
    price_to_book = _first_numeric(fundamentals, "PriceToBookRatio", "PriceToBookRatioTTM", "PriceToBook")
    ev_to_ebitda = _first_numeric(fundamentals, "EVToEBITDA")
    beta = _clamp(_first_numeric(fundamentals, "Beta") or 1.0, 0.7, 2.0)
    risk_free_rate, risk_free_label, market_risk_premium, market_risk_premium_source = _get_market_rates_with_sources()

    price_targets = (analyst_recommendations.get("price_targets") or {}) if isinstance(analyst_recommendations, dict) else {}
    target_low = _safe_float(price_targets.get("low"))
    target_avg = _safe_float(price_targets.get("average"))
    target_high = _safe_float(price_targets.get("high"))

    methods: Dict[str, Dict[str, float]] = {}
    method_weights: Dict[str, float] = {}

    if forward_pe or trailing_pe:
        base_pe = forward_pe or trailing_pe or 18.0
        fair_pe = 18.0 if risk_free_rate >= 0.04 else 20.0
        ratio = fair_pe / max(base_pe, 1.0)
        pe_base = max(current_price * ratio, 0.01)
        methods["P/E Regime"] = {
            "bear": max(pe_base * 0.90, 0.01),
            "base": pe_base,
            "bull": max(pe_base * 1.10, 0.01),
        }
        method_weights["P/E Regime"] = 1.0 + (0.15 if forward_pe else 0.0)

    if price_to_book:
        fair_pb = 3.0 if beta > 1.1 else 2.4
        ratio = fair_pb / max(price_to_book, 0.1)
        pb_base = max(current_price * ratio, 0.01)
        methods["P/B Regime"] = {
            "bear": max(pb_base * 0.92, 0.01),
            "base": pb_base,
            "bull": max(pb_base * 1.08, 0.01),
        }
        method_weights["P/B Regime"] = 0.8

    if ev_to_ebitda:
        fair_ev_ebitda = 13.0 if risk_free_rate >= 0.04 else 15.0
        ratio = fair_ev_ebitda / max(ev_to_ebitda, 1.0)
        ev_base = max(current_price * ratio, 0.01)
        methods["EV/EBITDA Regime"] = {
            "bear": max(ev_base * 0.90, 0.01),
            "base": ev_base,
            "bull": max(ev_base * 1.10, 0.01),
        }
        method_weights["EV/EBITDA Regime"] = 0.9

    if target_avg:
        methods["Market Target"] = {
            "bear": max(target_low or (target_avg * 0.92), 0.01),
            "base": max(target_avg, 0.01),
            "bull": max(target_high or (target_avg * 1.08), 0.01),
        }
        method_weights["Market Target"] = 0.7

    if not methods:
        return _valuation_unavailable(ticker, current_price,
            "ETF valuation requires NAV/look-through fundamentals or supported relative valuation inputs")

    total_weight = sum(method_weights.values()) or 1.0
    normalized_weights = {method: weight / total_weight for method, weight in method_weights.items()}

    rows = []
    for method_name, scenarios in methods.items():
        implied_value = sum(
            float(scenarios[scenario]) * float(DEFAULT_SCENARIO_WEIGHTS[scenario])
            for scenario in ("bear", "base", "bull")
        )
        rows.append({
            "method": method_name,
            "bear": float(scenarios["bear"]),
            "base": float(scenarios["base"]),
            "bull": float(scenarios["bull"]),
            "weight": float(normalized_weights[method_name]),
            "implied_value": implied_value,
        })

    weighted_avg = {
        "bear": sum(row["bear"] * row["weight"] for row in rows),
        "base": sum(row["base"] * row["weight"] for row in rows),
        "bull": sum(row["bull"] * row["weight"] for row in rows),
        "weight": sum(row["weight"] for row in rows),
        "implied_value": sum(row["implied_value"] * row["weight"] for row in rows),
    }
    valuation_summary = {
        "method_weights": normalized_weights,
        "scenario_weights": DEFAULT_SCENARIO_WEIGHTS,
        "rows": rows,
        "weighted_avg": weighted_avg,
    }

    fair_value_bear = weighted_avg["bear"]
    fair_value_base = weighted_avg["base"]
    fair_value_bull = weighted_avg["bull"]
    current_discount_pct = ((fair_value_base - current_price) / fair_value_base * 100.0) if fair_value_base > 0 else 0.0

    base_values = [row["base"] for row in rows]
    dispersion = (pstdev(base_values) / max(sum(base_values) / len(base_values), 1e-9)) if len(base_values) >= 2 else 0.0
    
    # For ETFs with extreme method divergence (>50%), automatically reduce conviction
    if len(base_values) >= 2:
        max_val = max(base_values)
        min_val = min(base_values)
        method_divergence_pct = ((max_val - min_val) / fair_value_base * 100.0) if fair_value_base > 0 else 0.0
        
        if method_divergence_pct > 50:
            # Extreme divergence - force low conviction
            valuation_conviction = "low"
        elif dispersion < 0.10:
            valuation_conviction = "high"
        elif dispersion < 0.20:
            valuation_conviction = "medium"
        else:
            valuation_conviction = "low"
    else:
        valuation_conviction = "low"  # One method cannot establish cross-method confidence.
    
    valuation_score = _deterministic_score(current_discount_pct, valuation_conviction)

    valuation_bridge = {
        "current_price": current_price,
        "growth_premium": 0.0,
        "multiple_expansion": max(fair_value_base - current_price, 0.0),
        "risk_discount": max(current_price - fair_value_base, 0.0),
        "fair_value": fair_value_base,
    }
    # These relative scenarios do not model DCF parameter sensitivities.
    valuation_sensitivity = {key: None for key in ("fcf_growth_rate", "wacc", "terminal_growth", "exit_multiple")}


    key_assumptions = [
        f"Instrument type: {quote_type} - aggregate valuation regime analysis used instead of single-company intrinsic DCF",
        f"Rates context: risk-free {risk_free_rate*100:.2f}%, market risk premium {market_risk_premium*100:.2f}%",
        f"Method weights: " + ", ".join(f"{method} {normalized_weights[method]*100:.1f}%" for method in normalized_weights),
    ]
    key_assumptions.extend(_rate_warnings(risk_free_label, risk_free_rate, market_risk_premium_source, market_risk_premium))
    if forward_pe or trailing_pe:
        key_assumptions.append(
            f"P/E inputs: trailing {trailing_pe:.2f}x, forward {forward_pe:.2f}x; fair band anchored near {'18.0x' if risk_free_rate >= 0.04 else '20.0x'}"
            if trailing_pe is not None and forward_pe is not None
            else f"P/E input: {(forward_pe if forward_pe is not None else trailing_pe):.2f}x"
        )
    if price_to_book:
        key_assumptions.append(f"Price/book input: {price_to_book:.2f}x")
    if ev_to_ebitda:
        key_assumptions.append(f"EV/EBITDA input: {ev_to_ebitda:.2f}x")
    if target_avg:
        key_assumptions.append(
            f"Analyst target context: low {target_low:.2f}, average {target_avg:.2f}, high {target_high:.2f}"
            if target_low is not None and target_high is not None
            else f"Analyst target context: average {target_avg:.2f}"
        )

    return {
        "ticker": ticker.upper(),
        "instrument_type": quote_type,
        "instrument_name": name,
        "current_price": current_price,
        # No intrinsic DCF for an index/ETF, and a regime may be missing when its
        # input was not reported. Null (not 0.0) so the analyst and the report show
        # the method as left out instead of a $0 fair value.
        "dcf": {"bear": None, "base": None, "bull": None},
        "pe_comps": methods.get("P/E Regime", methods.get("Price Regime", {"bear": None, "base": None, "bull": None})),
        "ev_ebitda": methods.get("EV/EBITDA Regime", methods.get("Market Target", {"bear": None, "base": None, "bull": None})),
        "method_scenarios_text": format_method_scenarios_text(
            None,
            methods.get("P/E Regime", methods.get("Price Regime")),
            methods.get("EV/EBITDA Regime", methods.get("Market Target")),
        ),
        "valuation_summary": valuation_summary,
        "fair_value_bear": fair_value_bear,
        "fair_value_base": fair_value_base,
        "fair_value_bull": fair_value_bull,
        "current_discount_pct": current_discount_pct,
        "valuation_score": valuation_score,
        "valuation_conviction": valuation_conviction,
        "valuation_bridge": valuation_bridge,
        "valuation_sensitivity": valuation_sensitivity,
        "valuation_key_assumptions": key_assumptions,
        "inputs": {
            "quote_type": quote_type,
            "trailing_pe": trailing_pe,
            "forward_pe": forward_pe,
            "price_to_book": price_to_book,
            "ev_to_ebitda": ev_to_ebitda,
            "beta": beta,
            "analyst_price_targets": {"low": target_low, "average": target_avg, "high": target_high},
            "valuation_mode": "index_etf_relative",
            "market_risk_premium": market_risk_premium,
            "market_risk_premium_source": market_risk_premium_source,
        },
    }


def _selection_note(
    universe_loaded: bool,
    selected_count: int,
    skipped_count: int,
    aborted_on_errors: bool = False,
    hit_fetch_cap: bool = False,
) -> str:
    if not universe_loaded:
        return (
            "Peer universe unavailable (stocks list could not be loaded); "
            "no peer comparison was possible."
        )
    if selected_count < 3:
        note = "Fewer than 3 valid peers were found; report should state the peer set is limited."
    else:
        note = "Peer set satisfied the minimum target."
    if aborted_on_errors:
        # Without this the report would read an empty peer set as "this
        # company has no comparable peers" when the data service was down.
        note += (
            f" Peer search was cut short by data errors after {_MAX_CONSECUTIVE_PEER_FAILURES} failed "
            f"fetches in a row ({skipped_count} candidate(s) skipped); this does not mean no peers exist."
        )
    elif skipped_count:
        note += f" Peer set cut short by a data outage ({skipped_count} candidate(s) skipped)."
    if hit_fetch_cap and selected_count < 3:
        note += f" Peer search stopped after checking {_MAX_PEER_FETCHES} candidates."
    return note


@tool
def get_peer_comparables(
    ticker: Annotated[str, "ticker symbol"],
    curr_date: Annotated[Optional[str], "current date you are trading at, yyyy-mm-dd"] = None,
) -> str:
    """
    Retrieve deterministic peer comparable valuation multiples (P/E, EV/EBITDA, P/S)
    for a given ticker using a local ticker universe and real fundamentals.
    """
    require_info_service()
    ticker_upper = ticker.upper()

    fundamentals_payload = _json_loads_maybe(get_fundamentals_via_service(ticker_upper))
    fundamentals = fundamentals_payload.get("fundamentals") or {}
    company_profile = _extract_company_profile(fundamentals_payload)

    target_sector = _normalize_text(
        company_profile.get("sector") or fundamentals.get("Sector") or fundamentals.get("sector")
    )
    target_industry = _normalize_text(
        company_profile.get("industry") or fundamentals.get("Industry") or fundamentals.get("industry")
    )
    target_name = _normalize_text(
        company_profile.get("name") or company_profile.get("company_name") or fundamentals.get("Name") or ticker_upper
    )

    company_entry = _peer_metric_entry(
        ticker=ticker_upper,
        name=target_name,
        sector=target_sector,
        industry=target_industry,
        fundamentals=fundamentals if isinstance(fundamentals, dict) else {},
    )

    universe = _load_stocks_universe()
    # Pre-ranked before any network call, since only the first
    # _MAX_PEER_FETCHES get fetched. stocks.json has only ticker, name, sector
    # and industry (no market cap), so within each group file order is kept.
    same_industry_candidates = []
    same_sector_candidates = []
    for item in universe:
        if not isinstance(item, dict):
            continue
        candidate_ticker = _normalize_upper(item.get("ticker"))
        candidate_name = _normalize_text(item.get("name"))
        candidate_sector = _normalize_text(item.get("sector"))
        candidate_industry = _normalize_text(item.get("industry"))
        if not candidate_ticker or candidate_ticker == ticker_upper:
            continue
        if not _is_candidate_ticker_allowed(candidate_ticker, candidate_name):
            continue
        if target_industry and candidate_industry.casefold() == target_industry.casefold():
            same_industry_candidates.append(item)
        elif target_sector and candidate_sector.casefold() == target_sector.casefold():
            same_sector_candidates.append(item)
    candidate_universe = same_industry_candidates + same_sector_candidates

    # Extract target company characteristics for validation
    target_market_cap = _first_numeric(fundamentals, "MarketCapitalization")
    target_country = fundamentals.get("Country") or fundamentals.get("country")
    
    ranked_candidates = []
    skipped_peer_count = 0
    consecutive_failures = 0
    usable_peer_count = 0
    aborted_on_errors = False
    for item in candidate_universe[:_MAX_PEER_FETCHES]:
        if usable_peer_count >= _TARGET_PEER_COUNT:
            break
        candidate_ticker = _normalize_upper(item.get("ticker"))
        candidate_name = _normalize_text(item.get("name"))
        candidate_sector = _normalize_text(item.get("sector"))
        candidate_industry = _normalize_text(item.get("industry"))
        # Since T-203/T-211 a rate-limited provider answers 503, and a delisted
        # ticker still in stocks.json answers 404; either raises here. One bad
        # candidate must not throw away every other peer, so skip it. The
        # target's own call above stays unguarded (and at 90 s): without it we refuse.
        try:
            with fundamentals_timeout(_PEER_FETCH_TIMEOUT_SECONDS):
                candidate_payload = _json_loads_maybe(get_fundamentals_via_service(candidate_ticker))
        except requests.RequestException as exc:
            skipped_peer_count += 1
            consecutive_failures += 1
            logger.warning("Skipping peer %s for %s: fundamentals fetch failed (%s)", candidate_ticker, ticker_upper, exc)
            if consecutive_failures >= _MAX_CONSECUTIVE_PEER_FAILURES:
                aborted_on_errors = True
                logger.warning(
                    "Stopping peer search for %s after %d failed fetches in a row",
                    ticker_upper,
                    consecutive_failures,
                )
                break
            continue
        consecutive_failures = 0
        candidate_fundamentals = candidate_payload.get("fundamentals") or {}
        candidate_profile = _extract_company_profile(candidate_payload)
        
        # Enhanced validation: Size filter
        candidate_market_cap = _first_numeric(candidate_fundamentals, "MarketCapitalization")
        if target_market_cap and candidate_market_cap:
            # Calculate size ratio (larger / smaller)
            size_ratio = max(target_market_cap, candidate_market_cap) / min(target_market_cap, candidate_market_cap)
            # Skip peers with >10x size difference (different market dynamics)
            if size_ratio > 10.0:
                logger.debug(f"Skipping {candidate_ticker}: size ratio {size_ratio:.1f}x too large")
                continue
        
        # Enhanced validation: Geography filter
        candidate_country = candidate_fundamentals.get("Country") or candidate_fundamentals.get("country")
        geography_penalty = 1.0
        if target_country and candidate_country:
            if target_country != candidate_country:
                # Penalize international peers (different regulatory/tax environments)
                # But don't exclude them entirely (useful for global companies)
                geography_penalty = 0.7
                logger.debug(f"{candidate_ticker}: international peer ({candidate_country} vs {target_country}), applying 0.7x penalty")
        
        candidate_entry = _peer_metric_entry(
            ticker=candidate_ticker,
            name=candidate_profile.get("name") or candidate_name or candidate_ticker,
            sector=candidate_profile.get("sector") or candidate_sector,
            industry=candidate_profile.get("industry") or candidate_industry,
            fundamentals=candidate_fundamentals if isinstance(candidate_fundamentals, dict) else {},
        )
        if candidate_entry is None:
            continue
        
        # Apply geography penalty to ranking score
        candidate_entry["geography_penalty"] = geography_penalty
        ranked_candidates.append(candidate_entry)
        if int(candidate_entry.get("valid_metric_count") or 0) >= _MIN_VALID_PEER_METRICS:
            usable_peer_count += 1
    hit_fetch_cap = (
        not aborted_on_errors
        and usable_peer_count < _TARGET_PEER_COUNT
        and len(candidate_universe) > _MAX_PEER_FETCHES
    )

    ranked_candidates.sort(
        key=lambda item: _candidate_rank(
            item.get("sector", ""),
            item.get("industry", ""),
            target_sector,
            target_industry,
            int(item.get("valid_metric_count") or 0),
            item.get("geography_penalty", 1.0),
        ),
        reverse=True,
    )
    # Select up to 3 peers, but only those with sufficient data quality
    selected_peers = [
        p for p in ranked_candidates[:5]
        if p.get("valid_metric_count", 0) >= _MIN_VALID_PEER_METRICS
    ][:_TARGET_PEER_COUNT]

    result = {
        "ticker": ticker_upper,
        "company": company_entry or {
            "ticker": ticker_upper,
            "name": target_name or ticker_upper,
            "sector": target_sector,
            "industry": target_industry,
            "metrics": {
                "pe_ratio": _first_numeric(fundamentals, "ForwardPE", "TrailingPE"),
                "ev_to_ebitda": _first_numeric(fundamentals, "EVToEBITDA"),
                "price_to_sales": _first_numeric(fundamentals, "PriceToSalesRatioTTM", "PriceToSalesTrailing12Months"),
                "growth": _first_numeric(fundamentals, "QuarterlyRevenueGrowthYOY", "QuarterlyEarningsGrowthYOY"),
                "margin": _first_numeric(fundamentals, "OperatingMarginTTM", "ProfitMargin"),
            },
        },
        "selection_context": {
            "target_sector": target_sector or None,
            "target_industry": target_industry or None,
            "peer_target_count": _TARGET_PEER_COUNT,
            "selected_peer_count": len(selected_peers),
            "selection_policy": "same_industry_first_then_same_sector",
            "skipped_peer_count": skipped_peer_count,
            "peer_search_aborted_on_errors": aborted_on_errors,
            "note": _selection_note(
                bool(universe),
                len(selected_peers),
                skipped_peer_count,
                aborted_on_errors=aborted_on_errors,
                hit_fetch_cap=hit_fetch_cap,
            ),
        },
        "peers": selected_peers,
        "peer_averages": {
            "pe_ratio": _average_metric(selected_peers, "pe_ratio"),
            "ev_to_ebitda": _average_metric(selected_peers, "ev_to_ebitda"),
            "price_to_sales": _average_metric(selected_peers, "price_to_sales"),
            "growth": _average_metric(selected_peers, "growth"),
            "margin": _average_metric(selected_peers, "margin"),
        },
    }

    return json.dumps(result, indent=2)
