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
