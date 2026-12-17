"""Portfolio Risk Profiling: Analyze portfolio composition, exposures, and risk metrics."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional
from collections import defaultdict
import statistics

from ai_engine.processing.numbers import to_finite_float

logger = logging.getLogger(__name__)


# Portfolio deep research runs as its own process (backend/run_portfolio_deep_research.py)
# and already loads reports over HTTP from INFO_SERVICE_URL, so sector and beta come
# from the same public endpoints rather than from backend services, which ai_engine
# may not import (backend -> ai_engine only).
def _fetch_company_info_from_service(ticker: str) -> Dict[str, Any]:
    """Fetch company info (sector, industry) from the info service."""
    try:
        from ai_engine.tradingagents.datasources import info_service_client
        return info_service_client.get_company_info(ticker) or {}
    except Exception as e:
        logger.warning(f"Failed to fetch company info for {ticker}: {e}")
        return {}


def _fetch_extended_info_from_service(ticker: str) -> Dict[str, Any]:
    """Fetch extended info (beta, market cap) from the info service."""
    try:
        from ai_engine.tradingagents.datasources import info_service_client
        return info_service_client.get_extended_info(ticker) or {}
    except Exception as e:
        logger.warning(f"Failed to fetch extended info for {ticker}: {e}")
        return {}


class PortfolioRiskProfile:
    """Container for portfolio risk analysis results."""
    
    def __init__(self):
        self.sector_exposure: Dict[str, float] = {}
        self.market_cap_distribution: Dict[str, float] = {}
        self.concentration_risk: Dict[str, Any] = {}
        self.correlation_clusters: List[List[str]] = []
        self.volatility_metrics: Dict[str, float] = {}
        self.beta_analysis: Dict[str, Any] = {}
        self.risk_warnings: List[str] = []
        # None when too few parts were measured (see calculate_risk_score).
        self.risk_score: Optional[float] = None
        self.risk_score_parts: List[str] = []
        self.risk_score_max: Optional[float] = None
        # Tickers whose sector could not be found; left out of sector exposure,
        # sector scoring and clusters.
        self.sector_unknown: List[str] = []
        self.sector_analysis_available: bool = True
        
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for state storage."""
        return {
            "sector_exposure": self.sector_exposure,
            "market_cap_distribution": self.market_cap_distribution,
            "concentration_risk": self.concentration_risk,
            "correlation_clusters": self.correlation_clusters,
            "volatility_metrics": self.volatility_metrics,
            "beta_analysis": self.beta_analysis,
            "risk_warnings": self.risk_warnings,
            "risk_score": self.risk_score,
            "risk_score_parts": self.risk_score_parts,
            "risk_score_max": self.risk_score_max,
            "sector_unknown": self.sector_unknown,
            "sector_analysis_available": self.sector_analysis_available,
        }


# Values the reports or the info service use when they have no real sector. Counting
# them as a sector of their own turned a data outage into "100% exposed to Unknown"
# (+30 risk points) and lumped unrelated stocks into one "moves together" cluster.
_NO_SECTOR_VALUES = {"", "unknown", "n/a", "na", "none", "null", "-", "—"}

# If more than this share of tickers has no sector (or no beta), the picture is
# mostly guesswork, so we say it is not available instead of scoring the few we know.
# Beta uses the same rule: during an info-service outage only TSLA (2.3) came back
# for a 10-stock defensive portfolio, and it was reported as "130% more volatile".
_MAX_UNKNOWN_SHARE = 0.5
_MAX_UNKNOWN_SECTOR_SHARE = _MAX_UNKNOWN_SHARE
_MAX_UNKNOWN_BETA_SHARE = _MAX_UNKNOWN_SHARE

# Parts of the overall risk score and the most points each can add (in print order).
# Position count is known whenever there are tickers, so on its own it would turn
# "nothing else measured" into a confident-looking score; at least two are needed.
RISK_SCORE_PART_MAX: Dict[str, int] = {
    "sector": 30,
    "concentration": 25,
    "beta": 25,
    "positions": 20,
}
_MIN_RISK_SCORE_PARTS = 2


def _clean_sector(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.lower() in _NO_SECTOR_VALUES:
        return None
    return value


def _sector_from_reports(reports: Dict[str, Any]) -> Optional[str]:
    for key in ("fundamentals_analyst", "market_analyst"):
        content = reports.get(key)
        if isinstance(content, dict):
            sector = _clean_sector(content.get("sector")) or _clean_sector(content.get("Sector"))
            if sector:
                return sector

    for content in reports.values():
        if not isinstance(content, dict):
            continue
        sector = _clean_sector(content.get("sector")) or _clean_sector(content.get("Sector"))
        if sector:
            return sector
        analysis = content.get("analysis", "")
        if isinstance(analysis, str) and "sector:" in analysis.lower():
            for line in analysis.split("\n"):
                if "sector:" in line.lower():
                    words = line.split(":", 1)[1].split()
                    sector = _clean_sector(words[0]) if words else None
                    if sector:
                        return sector
    return None


def resolve_ticker_sectors(
    tickers: List[str],
    existing_reports: Dict[str, Dict[str, Any]],
) -> Dict[str, Optional[str]]:
    """
    Work out each ticker's sector once (reports first, then the info service), so
    sector exposure and correlation clusters use the same answer. None means unknown.
    """
    sectors: Dict[str, Optional[str]] = {}
    for ticker in tickers:
        key = ticker.upper()
        if key in sectors:
            continue
        report_data = existing_reports.get(key, {}) or {}
        reports = report_data.get("reports", {}) or {}
        sector = _sector_from_reports(reports) if isinstance(reports, dict) else None
        if sector is None:
            logger.info(f"Sector not found in reports for {ticker}, fetching from info service...")
            company_info = _fetch_company_info_from_service(ticker) or {}
            sector = _clean_sector(company_info.get("sector"))
            if sector:
                logger.info(f"Found sector for {ticker}: {sector}")
        sectors[key] = sector
    return sectors


def _unknown_sector_tickers(sectors: Dict[str, Optional[str]]) -> List[str]:
    return [t for t, s in sectors.items() if s is None]


def _sector_analysis_available(sectors: Dict[str, Optional[str]]) -> bool:
    if not sectors:
        return False
    unknown = len(_unknown_sector_tickers(sectors))
    return unknown / len(sectors) <= _MAX_UNKNOWN_SECTOR_SHARE


def calculate_sector_exposure(
    tickers: List[str],
    existing_reports: Dict[str, Dict[str, Any]],
    sectors: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, float]:
    """
    Sector -> percentage of the tickers whose sector is known. Tickers with no
    sector are left out; if most have none, returns {} (not available).
    """
    if sectors is None:
        sectors = resolve_ticker_sectors(tickers, existing_reports)
    if not _sector_analysis_available(sectors):
        return {}

    sector_counts: Dict[str, int] = defaultdict(int)
    for sector in sectors.values():
        if sector is not None:
            sector_counts[sector] += 1
    known = sum(sector_counts.values())
    if known == 0:
        return {}

    sector_exposure = {
        sector: (count / known) * 100
        for sector, count in sector_counts.items()
    }
    return dict(sorted(sector_exposure.items(), key=lambda x: x[1], reverse=True))


def calculate_concentration_risk(
    tickers: List[str],
    existing_reports: Dict[str, Dict[str, Any]],
    weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    Concentration from real position sizes: `weights` maps ticker -> size (any
    positive scale; normalised here).

    No position sizes are stored anywhere, and the old equal-weight guess made
    "top 3 concentration" just 300/N (4 tickers always read 75%), which then drove
    a warning, risk points and a made-up loss figure. Without usable weights the
    concentration values are None and concentration_available is False.
    """
    unique = list(dict.fromkeys(t.upper() for t in tickers))
    total = len(unique)
    result: Dict[str, Any] = {
        "top_3_concentration": None,
        "top_5_concentration": None,
        "herfindahl_index": None,
        "total_positions": total,
        "avg_position_size": None,
        "concentration_available": False,
    }

    sizes: Dict[str, float] = {}
    for ticker, value in (weights or {}).items():
        size = to_finite_float(value)
        if size is not None and size > 0:
            sizes[str(ticker).upper()] = size
    # Weights for only some of the tickers would make the rest silently 0%, so
    # refuse unless every ticker has a size.
    if total == 0 or any(t not in sizes for t in unique):
        return result

    weight_sum = sum(sizes[t] for t in unique)
    pcts = sorted((sizes[t] / weight_sum * 100 for t in unique), reverse=True)

    result.update({
        "top_3_concentration": round(sum(pcts[:3]), 2),
        "top_5_concentration": round(sum(pcts[:5]), 2),
        # Herfindahl-Hirschman Index: sum of squared percentage shares (0-10000).
        "herfindahl_index": round(sum(p ** 2 for p in pcts), 2),
        "avg_position_size": round(100.0 / total, 2),
        "concentration_available": True,
    })
    return result


def _beta_in(report: Any) -> Optional[float]:
    if not isinstance(report, dict):
        return None
    for key in ("beta", "Beta"):
        beta = to_finite_float(report.get(key))
        if beta is not None:
            return beta
    return None


def _resolve_ticker_beta(ticker: str, existing_reports: Dict[str, Dict[str, Any]]) -> Optional[float]:
    """Beta from the reports (preferred analysts first), then the info service. None if unusable."""
    report_data = existing_reports.get(ticker.upper(), {}) or {}
    reports = report_data.get("reports", {}) or {}
    if not isinstance(reports, dict):
        reports = {}

    for key in ("technical_analyst", "fundamentals_analyst", "market_analyst"):
        beta = _beta_in(reports.get(key))
        if beta is not None:
            return beta
    for content in reports.values():
        beta = _beta_in(content)
        if beta is not None:
            return beta

    logger.info(f"Beta not found in reports for {ticker}, fetching from info service...")
    beta = _beta_in(_fetch_extended_info_from_service(ticker) or {})
    if beta is not None:
        logger.info(f"Found beta for {ticker}: {beta}")
    return beta


def calculate_beta_analysis(
    tickers: List[str],
    existing_reports: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Portfolio beta as the average of the stocks whose beta is known.

    If more than half of the stocks have no usable beta, portfolio_beta is None:
    averaging the one or two that came back says nothing about the portfolio.
    beta_known / beta_unknown always say which stocks were used.
    """
    betas: Dict[str, float] = {}
    unknown: List[str] = []
    for ticker in tickers:
        key = ticker.upper()
        if key in betas or key in unknown:
            continue
        beta = _resolve_ticker_beta(ticker, existing_reports)
        if beta is None:
            unknown.append(key)
        else:
            betas[key] = beta

    total = len(betas) + len(unknown)
    result: Dict[str, Any] = {
        "portfolio_beta": None,
        "high_beta_count": 0,
        "low_beta_count": 0,
        "beta_known": list(betas),
        "beta_unknown": unknown,
    }
    if not betas or len(unknown) / total > _MAX_UNKNOWN_BETA_SHARE:
        return result

    values = list(betas.values())
    result.update({
        "portfolio_beta": round(statistics.mean(values), 2),
        "beta_std": round(statistics.stdev(values), 2) if len(values) > 1 else 0.0,
        "high_beta_count": sum(1 for b in values if b > 1.2),
        "low_beta_count": sum(1 for b in values if b < 0.8),
        "beta_range": f"{min(values):.2f} - {max(values):.2f}",
    })
    return result


def identify_correlation_clusters(
    tickers: List[str],
    existing_reports: Dict[str, Dict[str, Any]],
    sectors: Optional[Dict[str, Optional[str]]] = None,
) -> List[List[str]]:
    """
    Groups of 2+ stocks in the same real sector (likely to move together).
    Tickers with no known sector are never grouped.
    """
    if sectors is None:
        sectors = resolve_ticker_sectors(tickers, existing_reports)

    sector_groups: Dict[str, List[str]] = defaultdict(list)
    for ticker, sector in sectors.items():
        if sector is not None:
            sector_groups[sector].append(ticker)

    return [group for group in sector_groups.values() if len(group) >= 2]


def generate_risk_warnings(
    profile: PortfolioRiskProfile,
    tickers: List[str],
) -> List[str]:
    """
    Generate specific risk warnings based on portfolio analysis.
    Returns list of warning strings.
    """
    warnings = []
    
    # Say plainly which sectors are missing rather than scoring them as a sector.
    if tickers and not profile.sector_analysis_available:
        warnings.append(
            "Sector analysis is not available: sector unknown for "
            f"{len(profile.sector_unknown)} of {len(set(t.upper() for t in tickers))} stocks "
            f"({', '.join(profile.sector_unknown)})."
        )
    elif profile.sector_unknown:
        warnings.append(
            f"Sector unknown for: {', '.join(profile.sector_unknown)}. "
            f"These stocks are left out of the sector exposure."
        )
    
    # Sector concentration warning
    if profile.sector_exposure:
        max_sector, max_pct = max(profile.sector_exposure.items(), key=lambda x: x[1])
        if max_pct > 40:
            warnings.append(
                f"High sector concentration: {max_pct:.1f}% in {max_sector}. "
                f"Sector-specific risks could significantly impact portfolio."
            )
    
    # Position concentration warning (only from real position sizes)
    conc = profile.concentration_risk
    top_3 = conc.get("top_3_concentration")
    if top_3 is not None and top_3 > 50:
        warnings.append(
            f"Top 3 positions represent {conc['top_3_concentration']:.1f}% of portfolio. "
            f"Consider diversification to reduce single-stock risk."
        )
    
    # Beta warning. With no portfolio beta (most stocks missing one) there is no
    # beta warning at all; the summary prompt says why instead.
    beta_data = profile.beta_analysis
    if beta_data.get("portfolio_beta") is not None:
        beta = beta_data["portfolio_beta"]
        if beta_data.get("beta_unknown"):
            warnings.append(
                f"Beta unknown for: {', '.join(beta_data['beta_unknown'])}. "
                f"Portfolio beta is the average of the other "
                f"{len(beta_data.get('beta_known', []))} stocks."
            )
        if beta > 1.3:
            warnings.append(
                f"High portfolio beta ({beta:.2f}). Portfolio is {((beta - 1) * 100):.0f}% "
                f"more volatile than market. Expect larger swings in both directions."
            )
        elif beta < 0.7:
            warnings.append(
                f"Low portfolio beta ({beta:.2f}). Portfolio may underperform in bull markets "
                f"but provide downside protection in corrections."
            )
    
    # Correlation cluster warning
    if profile.correlation_clusters:
        largest_cluster = max(profile.correlation_clusters, key=len)
        if len(largest_cluster) >= 4:
            warnings.append(
                f"Large correlation cluster detected: {len(largest_cluster)} stocks likely move together "
                f"({', '.join(largest_cluster[:5])}{'...' if len(largest_cluster) > 5 else ''}). "
                f"Diversification benefit may be limited."
            )
    
    # Small portfolio warning
    if len(tickers) < 5:
        warnings.append(
            f"Portfolio has only {len(tickers)} positions. Consider adding more stocks "
            f"to reduce idiosyncratic risk."
        )
    
    # Over-diversification warning
    if len(tickers) > 30:
        warnings.append(
            f"Portfolio has {len(tickers)} positions. May be over-diversified, "
            f"making it difficult to outperform market indices."
        )
    
    return warnings


def calculate_risk_score(profile: PortfolioRiskProfile) -> Optional[float]:
    """
    Overall risk score (higher = riskier) from the parts that were measured.

    Each part only adds points, so a part with no data silently counted as "no
    risk": with nothing measured the report showed 0/100, the best possible score.
    Now a part counts only when it was measured; with fewer than
    _MIN_RISK_SCORE_PARTS measured the score is None. The parts used and the most
    they can add up to are stored on the profile (risk_score_parts /
    risk_score_max), because without position sizes the score can never reach 100.
    """
    score = 0.0
    parts: List[str] = []

    # Sector concentration (0-30 points)
    if profile.sector_exposure:
        parts.append("sector")
        max_sector_pct = max(profile.sector_exposure.values())
        if max_sector_pct > 50:
            score += 30
        elif max_sector_pct > 40:
            score += 20
        elif max_sector_pct > 30:
            score += 10

    # Position concentration (0-25 points)
    conc = profile.concentration_risk
    top_3 = conc.get("top_3_concentration")
    if top_3 is not None:
        parts.append("concentration")
        if top_3 > 60:
            score += 25
        elif top_3 > 50:
            score += 15
        elif top_3 > 40:
            score += 8

    # Beta risk (0-25 points)
    beta = profile.beta_analysis.get("portfolio_beta")
    if beta is not None:
        parts.append("beta")
        if beta > 1.5:
            score += 25
        elif beta > 1.3:
            score += 15
        elif beta > 1.1:
            score += 8
        elif beta < 0.6:
            score += 10  # Low beta also a risk (opportunity cost)

    # Diversification (0-20 points)
    total_positions = conc.get("total_positions") or 0
    if total_positions > 0:
        parts.append("positions")
        if total_positions < 5:
            score += 20
        elif total_positions < 10:
            score += 10
        elif total_positions > 40:
            score += 5  # Over-diversification

    if len(parts) < _MIN_RISK_SCORE_PARTS:
        profile.risk_score_parts = []
        profile.risk_score_max = None
        return None
    profile.risk_score_parts = parts
    profile.risk_score_max = float(sum(RISK_SCORE_PART_MAX[p] for p in parts))
    return round(score, 1)


def analyze_portfolio_risk(
    tickers: List[str],
    existing_reports: Dict[str, Dict[str, Any]],
    weights: Optional[Dict[str, float]] = None,
) -> PortfolioRiskProfile:
    """
    Main function: Perform comprehensive portfolio risk analysis.
    Returns PortfolioRiskProfile with all metrics.
    """
    logger.info("Analyzing portfolio risk for %d tickers", len(tickers))
    
    profile = PortfolioRiskProfile()
    
    # Calculate all risk metrics
    sectors = resolve_ticker_sectors(tickers, existing_reports)
    profile.sector_unknown = _unknown_sector_tickers(sectors)
    profile.sector_analysis_available = _sector_analysis_available(sectors)
    profile.sector_exposure = calculate_sector_exposure(tickers, existing_reports, sectors)
    profile.concentration_risk = calculate_concentration_risk(tickers, existing_reports, weights)
    profile.beta_analysis = calculate_beta_analysis(tickers, existing_reports)
    profile.correlation_clusters = identify_correlation_clusters(tickers, existing_reports, sectors)
    
    # Generate warnings and risk score
    profile.risk_warnings = generate_risk_warnings(profile, tickers)
    profile.risk_score = calculate_risk_score(profile)
    
    logger.info(
        "Portfolio risk analysis complete | risk_score=%s | warnings=%d",
        profile.risk_score,
        len(profile.risk_warnings),
    )
    
    return profile


