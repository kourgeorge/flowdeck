"""Portfolio risk profiler: a missing sector must never be scored as a sector."""

from ai_engine.portfolio_deep_research import portfolio_risk_profiler as prp


def _patch(monkeypatch, sectors=None, beta=None):
    sectors = sectors or {}
    monkeypatch.setattr(
        prp, "_fetch_company_info_from_service",
        lambda t: {"sector": sectors[t.upper()]} if t.upper() in sectors else {},
    )
    monkeypatch.setattr(
        prp, "_fetch_extended_info_from_service",
        lambda t: {"beta": beta} if beta is not None else {},
    )


TEN = [f"T{i}" for i in range(10)]


def test_all_sectors_missing_is_not_scored(monkeypatch):
    _patch(monkeypatch)
    profile = prp.analyze_portfolio_risk(TEN, {})

    assert "Unknown" not in profile.sector_exposure
    assert profile.sector_exposure == {}
    assert profile.correlation_clusters == []
    assert profile.sector_unknown == TEN
    assert profile.sector_analysis_available is False
    # 10 equal positions: top 3 = 30%, no beta, 10 positions -> nothing scores.
    assert profile.risk_score == 0.0
    text = " ".join(profile.risk_warnings)
    assert "not available" in text and "sector unknown" in text
    assert "move together" not in text
    assert "concentration" not in text.lower()


def test_unknown_values_from_service_are_left_out(monkeypatch):
    _patch(monkeypatch, {t: "N/A" for t in TEN[:2]} | {t: "Technology" for t in TEN[2:5]}
           | {t: "Energy" for t in TEN[5:]})
    profile = prp.analyze_portfolio_risk(TEN, {})

    assert profile.sector_unknown == ["T0", "T1"]
    assert profile.sector_exposure == {"Energy": 62.5, "Technology": 37.5}
    assert any(w.startswith("Sector unknown for: T0, T1") for w in profile.risk_warnings)


def test_five_different_sectors_form_no_cluster(monkeypatch):
    sectors = dict(zip("ABCDE", ["Technology", "Energy", "Utilities", "Healthcare", "Financials"]))
    _patch(monkeypatch, sectors)
    profile = prp.analyze_portfolio_risk(list("ABCDE"), {})

    assert profile.correlation_clusters == []
    assert not any("move together" in w for w in profile.risk_warnings)


def test_same_real_sector_forms_one_cluster(monkeypatch):
    # B's sector comes from its report, C's from the service: both are used.
    _patch(monkeypatch, {"A": "Energy", "C": "Technology"})
    reports = {"B": {"reports": {"fundamentals_analyst": {"sector": "Technology"}}}}
    profile = prp.analyze_portfolio_risk(["A", "B", "C"], reports)

    assert profile.correlation_clusters == [["B", "C"]]


def test_normal_portfolio_exposure_unchanged(monkeypatch):
    _patch(monkeypatch, {"A": "Technology", "B": "Technology", "C": "Energy", "D": "Utilities"})
    exposure = prp.calculate_sector_exposure(list("ABCD"), {})
    assert exposure == {"Technology": 50.0, "Energy": 25.0, "Utilities": 25.0}
    assert prp.analyze_portfolio_risk(list("ABCD"), {}).sector_unknown == []


# --- Beta: refuse a portfolio beta when most stocks have none ---

from ai_engine.portfolio_deep_research import portfolio_interrogator as pi
from ai_engine.portfolio_deep_research.prompts import RISK_PROFILE_SUMMARY_USER, format_portfolio_beta

DEFENSIVE = ["TSLA", "KO", "PG", "JNJ", "PEP", "WMT", "DUK", "SO", "CL", "MCD"]


def _patch_betas(monkeypatch, betas):
    monkeypatch.setattr(prp, "_fetch_company_info_from_service", lambda t: {})
    monkeypatch.setattr(
        prp, "_fetch_extended_info_from_service",
        lambda t: {"beta": betas[t.upper()]} if t.upper() in betas else {},
    )


def test_one_beta_of_ten_gives_no_portfolio_beta(monkeypatch):
    # The outage case: only TSLA came back, and it used to set the portfolio beta.
    _patch_betas(monkeypatch, {"TSLA": 2.3})
    profile = prp.analyze_portfolio_risk(DEFENSIVE, {})
    beta = profile.beta_analysis

    assert beta["portfolio_beta"] is None
    assert beta["high_beta_count"] == 0 and beta["low_beta_count"] == 0
    assert beta["beta_known"] == ["TSLA"]
    assert beta["beta_unknown"] == DEFENSIVE[1:]
    assert not any("beta" in w.lower() for w in profile.risk_warnings)
    # Sector, concentration and size all score 0 here, so any points would be beta's.
    assert profile.risk_score == 0.0
    assert pi.generate_beta_questions(beta, DEFENSIVE) == []

    line = format_portfolio_beta(beta)
    assert line == "not available (beta missing for 9 of 10 stocks)"
    assert "Portfolio beta: not available (beta missing for 9 of 10 stocks)" in (
        RISK_PROFILE_SUMMARY_USER.format(
            tickers="", risk_score=0, sector_exposure={}, top_3_concentration=30,
            portfolio_beta=line, correlation_clusters=[], risk_warnings="",
        )
    )


def test_six_of_ten_known_averages_only_those(monkeypatch):
    known = dict(zip(TEN[:6], [0.5, 0.7, 0.9, 1.1, 1.3, 1.5]))
    _patch_betas(monkeypatch, known)
    profile = prp.analyze_portfolio_risk(TEN, {})
    beta = profile.beta_analysis

    assert beta["portfolio_beta"] == 1.0
    assert beta["beta_known"] == TEN[:6]
    assert beta["beta_unknown"] == TEN[6:]
    assert any(w.startswith("Beta unknown for: T6, T7, T8, T9") for w in profile.risk_warnings)
    assert "beta missing for T6, T7, T8, T9" in format_portfolio_beta(beta)


def test_string_beta_counts_and_nan_is_skipped(monkeypatch):
    _patch_betas(monkeypatch, {"C": float("nan")})
    reports = {
        "A": {"reports": {"fundamentals_analyst": {"beta": "1.2"}}},
        # NaN in the report must not hide the real value further down.
        "B": {"reports": {"technical_analyst": {"beta": float("nan")},
                          "market_analyst": {"Beta": 0.8}}},
    }
    beta = prp.calculate_beta_analysis(["A", "B", "C"], reports)

    assert beta["beta_known"] == ["A", "B"]
    assert beta["beta_unknown"] == ["C"]
    assert beta["portfolio_beta"] == 1.0
