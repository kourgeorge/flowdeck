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
    # Only the position count is known: too little for an overall score.
    assert profile.risk_score is None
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
    # No sector, beta or position sizes: no overall score at all.
    assert profile.risk_score is None
    assert pi.generate_beta_questions(beta, DEFENSIVE) == []

    line = format_portfolio_beta(beta)
    assert line == "not available (beta missing for 9 of 10 stocks)"
    assert "Portfolio beta: not available (beta missing for 9 of 10 stocks)" in (
        RISK_PROFILE_SUMMARY_USER.format(
            tickers="", risk_score=0, sector_exposure={}, position_concentration="",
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


# --- Concentration: refuse to compute without real position sizes ---

from ai_engine.portfolio_deep_research.prompts import format_position_concentration


def test_no_weights_gives_no_concentration(monkeypatch):
    # The old equal-weight guess made 4 tickers always read "top 3 = 75%".
    _patch(monkeypatch)
    profile = prp.analyze_portfolio_risk(list("ABCD"), {})
    conc = profile.concentration_risk

    for key in ("top_3_concentration", "top_5_concentration",
                "herfindahl_index", "avg_position_size"):
        assert conc[key] is None
    assert conc["total_positions"] == 4
    assert conc["concentration_available"] is False
    assert not any("Top 3 positions" in w for w in profile.risk_warnings)
    # Only the position count is known, so there is no overall score.
    assert profile.risk_score is None
    assert any("only 4 positions" in w for w in profile.risk_warnings)

    questions = pi.generate_concentration_questions(conc, list("ABCD"))
    assert not any("top 3" in q.question for q in questions)
    assert any("4 stocks enough" in q.question for q in questions)


def test_explicit_weights_are_used():
    conc = prp.calculate_concentration_risk(
        list("ABC"), {}, weights={"A": 0.9, "B": 0.05, "C": 0.05},
    )
    assert conc["concentration_available"] is True
    assert conc["top_3_concentration"] == 100.0
    assert conc["top_5_concentration"] == 100.0
    # 90^2 + 5^2 + 5^2
    assert conc["herfindahl_index"] == 8150.0
    assert conc["total_positions"] == 3


def test_weights_missing_a_ticker_are_refused():
    conc = prp.calculate_concentration_risk(list("ABC"), {}, weights={"A": 0.9, "B": 0.1})
    assert conc["top_3_concentration"] is None
    assert conc["concentration_available"] is False


def test_prompt_says_concentration_not_available():
    conc = prp.calculate_concentration_risk(list("ABCD"), {})
    line = format_position_concentration(conc)
    assert line == "not available (no position sizes)"
    text = RISK_PROFILE_SUMMARY_USER.format(
        tickers="A, B, C, D", risk_score=20, sector_exposure={},
        position_concentration=line, portfolio_beta="", correlation_clusters=[],
        risk_warnings="",
    )
    assert "Position concentration: not available (no position sizes)" in text


# --- Overall risk score: refuse when its parts weren't measured ---

from ai_engine.portfolio_deep_research.prompts import (
    PORTFOLIO_QUESTIONS_INTRO_USER, format_risk_score,
)


def test_nothing_measured_gives_no_risk_score(monkeypatch):
    # It used to read 0/100, the best possible score, with nothing measured.
    _patch(monkeypatch)
    profile = prp.analyze_portfolio_risk(TEN, {})
    data = profile.to_dict()

    assert data["risk_score"] is None
    assert data["risk_score_parts"] == []
    assert data["risk_score_max"] is None
    line = format_risk_score(data)
    assert line == "not available (sector, beta and position sizes missing)"
    assert "Risk Score: not available" in PORTFOLIO_QUESTIONS_INTRO_USER.format(
        tickers="", risk_score=line, questions_list="",
    )
    assert pi.generate_behavioral_questions(TEN, None) == []
    questions = pi.generate_portfolio_questions(TEN, data)
    assert not any(q.category == "behavioral" for q in questions)


def test_sector_and_beta_score_out_of_their_real_max(monkeypatch):
    # No position sizes, so the score can't reach 100 and must not say "/100".
    _patch(monkeypatch, {"A": "Technology", "B": "Technology", "C": "Energy", "D": "Utilities"},
           beta=1.4)
    profile = prp.analyze_portfolio_risk(list("ABCD"), {})

    # Sector 50% (+20), beta 1.4 (+15), 4 positions (+20).
    assert profile.risk_score == 55.0
    assert profile.risk_score_parts == ["sector", "beta", "positions"]
    assert profile.risk_score_max == 75.0
    line = format_risk_score(profile.to_dict())
    assert line == "55 out of a possible 75 (based on: sector, beta, number of positions)"
    assert "/100" not in line


def test_high_score_question_names_the_real_max():
    questions = pi.generate_behavioral_questions(list("ABCD"), 65.0, 75.0)
    assert len(questions) == 1
    assert "65 out of a possible 75" in questions[0].context
