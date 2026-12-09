"""
Floored scenarios stay out of the bear / bull blend (T-231).

T-209 dropped the DCF only when the *base* case had no positive equity value.
An indebted company whose bear case no longer covers net debt still blended
the DCF's $1.00 floor (and EV/EBITDA's $0.01 floor) into the bear fair value
as if it were a real value.
"""
import typing

import pytest

from ai_engine.tradingagents.agents.utils import valuation_tools as vt
from ai_engine.tradingagents.agents.utils.valuation import rates as vt_rates
from ai_engine.tradingagents.agents.utils.valuation.statements import (
    _dcf_equity_value,
    _discounted_cash_flow_value,
)

FLOORS = (1.0, 0.01)


@pytest.fixture(autouse=True)
def _fixed_market_rates(monkeypatch):
    monkeypatch.setattr(vt_rates, "_fetch_market_rates", lambda: None)


def _statements(total_debt, fcf=500_000_000, cash=500_000_000):
    return {"statements": {
        "balance_sheet": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalDebt": total_debt,
             "cashAndCashEquivalents": cash},
        ], "quarterlyReports": []}},
        "cashflow": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "freeCashFlow": fcf},
        ], "quarterlyReports": []}},
        "income_statement": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalRevenue": 10_000_000_000,
             "netIncome": 200_000_000},
        ]}},
    }}


def _run(total_debt):
    return vt.calculate_multi_method_valuation_data(
        ticker="DEBT",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
            "EBITDA": 1_500_000_000,
        },
        statements_payload=_statements(total_debt),
    )


def _assumptions(result):
    return "\n".join(result["valuation_key_assumptions"])


def test_scout_repro_bear_dcf_is_floored():
    # FCF 100, net debt 1200, 100 shares; growth 0/5/10%, WACC 11/10/9%,
    # terminal growth 2/2.5/3%: the bear equity value is -157.8, and the
    # per-share DCF only shows $1.00 because of the floor.
    scenarios = {"bear": (0.0, 0.11, 0.02), "base": (0.05, 0.10, 0.025), "bull": (0.10, 0.09, 0.03)}
    equity = {k: _dcf_equity_value(100, g, w, tg, 1200, 5) for k, (g, w, tg) in scenarios.items()}
    assert equity["bear"] == pytest.approx(-157.83, abs=0.01)
    assert equity["base"] > 0 and equity["bull"] > 0
    assert _discounted_cash_flow_value(100, 0.0, 0.11, 0.02, 1200, 100, 5) == 1.0


def test_summary_bear_is_na_when_a_weighted_method_has_no_bear_value():
    summary = vt.calculate_valuation_summary(
        dcf={"bear": None, "base": 3.19, "bull": 11.11},
        pe_comps={"bear": 8.0, "base": 10.0, "bull": 12.0},
        ev_ebitda={"bear": 6.0, "base": 9.0, "bull": 12.0},
        method_weights={"DCF": 0.4, "P/E Comps": 0.3, "EV/EBITDA": 0.3},
    )
    avg = summary["weighted_avg"]
    # No re-weighting of the bear case over the other methods: it is n/a.
    assert avg["bear"] is None
    assert avg["base"] == pytest.approx(3.19 * 0.4 + 10.0 * 0.3 + 9.0 * 0.3)
    assert avg["bull"] == pytest.approx(11.11 * 0.4 + 12.0 * 0.3 + 12.0 * 0.3)
    assert avg["implied_value"] is None
    dcf_row = next(row for row in summary["rows"] if row["method"] == "DCF")
    assert dcf_row["bear"] is None
    assert dcf_row["implied_value"] is None
    pe_row = next(row for row in summary["rows"] if row["method"] == "P/E Comps")
    assert pe_row["implied_value"] == pytest.approx(8.0 * 0.25 + 10.0 * 0.5 + 12.0 * 0.25)


def test_summary_ignores_gaps_in_zero_weight_methods():
    summary = vt.calculate_valuation_summary(
        dcf={"bear": None, "base": 3.19, "bull": 11.11},
        pe_comps={"bear": 8.0, "base": 10.0, "bull": 12.0},
        ev_ebitda={"bear": None, "base": None, "bull": None},
        method_weights={"DCF": 0.0, "P/E Comps": 1.0, "EV/EBITDA": 0.0},
    )
    assert summary["weighted_avg"]["bear"] == pytest.approx(8.0)
    assert summary["weighted_avg"]["implied_value"] == pytest.approx(10.0)


def test_analyst_schema_accepts_na_scenarios():
    # The tool's own output must fit the shape the model has to return,
    # otherwise the structured report falls back to plain narrative.
    from ai_engine.tradingagents.agents.analysts import valuation_analyst as va

    summary = vt.calculate_valuation_summary(
        dcf={"bear": None, "base": 3.19, "bull": 11.11},
        pe_comps={"bear": 8.0, "base": 10.0, "bull": 12.0},
        ev_ebitda={"bear": 6.0, "base": 9.0, "bull": 12.0},
        method_weights={"DCF": 0.4, "P/E Comps": 0.3, "EV/EBITDA": 0.3},
    )
    table = va.ValuationSummaryTable(rows=summary["rows"], weighted_avg=summary["weighted_avg"])
    assert table.weighted_avg.bear is None
    fields = va.ValuationAnalysisOutput.model_fields
    for name in ("fair_value_bear", "fair_value_bull", "probability_distribution", "scenario_interpretation"):
        assert type(None) in typing.get_args(fields[name].annotation), name


def test_negative_bear_dcf_makes_bear_fair_value_na():
    # Net debt $8.5B: the base DCF still has equity, the bear case does not.
    result = _run(total_debt=9_000_000_000)

    assert result["valuation_available"] is True
    assert result["dcf"]["bear"] is None
    assert result["dcf"]["base"] is not None and result["dcf"]["base"] > 1.0
    summary = result["valuation_summary"]
    assert summary["method_weights"]["DCF"] > 0.0
    assert result["fair_value_bear"] is None
    assert summary["weighted_avg"]["bear"] is None
    assert summary["weighted_avg"]["implied_value"] is None
    bear_cells = [row["bear"] for row in summary["rows"]]
    assert not any(v in FLOORS for v in bear_cells if v is not None)
    assert result["fair_value_bull"] is not None and result["fair_value_base"] is not None
    assert "Bear case n/a: DCF bear cash flows do not cover net debt" in _assumptions(result)
    assert "DCF: bear n/a" in result["method_scenarios_text"]
    # No distribution or scenario reading without a bear end.
    assert result["probability_distribution"] == {}
    assert result["scenario_interpretation"] == {}


def test_negative_bear_ev_ebitda_is_none_not_a_penny():
    # Net debt $19.5B: EBITDA 1.5B x 14 covers it in the base case only.
    result = _run(total_debt=20_000_000_000)

    assert result["valuation_available"] is True
    assert result["ev_ebitda"]["bear"] is None
    assert result["ev_ebitda"]["base"] == pytest.approx(15.0)
    assert result["valuation_summary"]["method_weights"]["EV/EBITDA"] > 0.0
    # A P/E-only bear would sit above the P/E + EV/EBITDA base; n/a instead.
    assert result["fair_value_bear"] is None
    assert "Bear case n/a: EV/EBITDA bear EBITDA x multiple does not cover net debt" in _assumptions(result)


def test_negative_base_ev_ebitda_drops_the_method():
    result = _run(total_debt=25_000_000_000)

    assert result["valuation_available"] is True
    assert result["ev_ebitda"] == {"bear": None, "base": None, "bull": None}
    weights = result["valuation_summary"]["method_weights"]
    assert weights["EV/EBITDA"] == 0.0
    assert "EV/EBITDA" not in [row["method"] for row in result["valuation_summary"]["rows"]]
    assert "EV/EBITDA excluded (weight 0%): EBITDA x multiple does not cover net debt" in _assumptions(result)
    assert result["fair_value_base"] == pytest.approx(result["pe_comps"]["base"])
    assert result["valuation_sensitivity"]["exit_multiple"] is None


def test_all_positive_case_is_unchanged():
    # Numbers recorded before T-231 with the same inputs.
    result = _run(total_debt=1_000_000_000)

    assert result["dcf"] == {
        "bear": pytest.approx(61.780348165261515),
        "base": pytest.approx(90.25657389236807),
        "bull": pytest.approx(144.190465086908),
    }
    assert result["ev_ebitda"] == {
        "bear": pytest.approx(173.5),
        "base": pytest.approx(205.0),
        "bull": pytest.approx(236.5),
    }
    assert result["fair_value_bear"] == pytest.approx(94.80356128018163, rel=1e-12)
    assert result["fair_value_base"] == pytest.approx(116.97765231465569, rel=1e-12)
    assert result["fair_value_bull"] == pytest.approx(146.56346873838248, rel=1e-12)
    assert result["current_discount_pct"] == pytest.approx(65.80543444964611, rel=1e-12)
    assert "excluded" not in _assumptions(result)
