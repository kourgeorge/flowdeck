"""
Floored scenarios stay out of the bear / bull blend (T-231).

T-209 dropped the DCF only when the *base* case had no positive equity value.
An indebted company whose bear case no longer covers net debt still blended
the DCF's $1.00 floor (and EV/EBITDA's $0.01 floor) into the bear fair value
as if it were a real value.
"""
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


def test_summary_blends_bear_only_over_methods_with_a_bear_value():
    summary = vt.calculate_valuation_summary(
        dcf={"bear": None, "base": 3.19, "bull": 11.11},
        pe_comps={"bear": 8.0, "base": 10.0, "bull": 12.0},
        ev_ebitda={"bear": 6.0, "base": 9.0, "bull": 12.0},
        method_weights={"DCF": 0.4, "P/E Comps": 0.3, "EV/EBITDA": 0.3},
    )
    avg = summary["weighted_avg"]
    # Bear: DCF's 40% is spread over the two methods that have a bear value.
    assert avg["bear"] == pytest.approx((8.0 * 0.3 + 6.0 * 0.3) / 0.6)
    assert avg["base"] == pytest.approx(3.19 * 0.4 + 10.0 * 0.3 + 9.0 * 0.3)
    assert avg["bull"] == pytest.approx(11.11 * 0.4 + 12.0 * 0.3 + 12.0 * 0.3)
    dcf_row = next(row for row in summary["rows"] if row["method"] == "DCF")
    assert dcf_row["bear"] is None
    # DCF implied value uses only base and bull (50/25 re-normalised).
    assert dcf_row["implied_value"] == pytest.approx((3.19 * 0.5 + 11.11 * 0.25) / 0.75)
    assert avg["bear"] not in FLOORS


def test_summary_scenario_with_no_method_is_none():
    summary = vt.calculate_valuation_summary(
        dcf={"bear": None, "base": 3.19, "bull": 11.11},
        pe_comps={"bear": None, "base": None, "bull": None},
        ev_ebitda={"bear": None, "base": None, "bull": None},
        method_weights={"DCF": 1.0, "P/E Comps": 0.0, "EV/EBITDA": 0.0},
    )
    assert summary["weighted_avg"]["bear"] is None
    assert summary["weighted_avg"]["base"] == pytest.approx(3.19)


def test_negative_bear_dcf_left_out_of_bear_fair_value():
    # Net debt $8.5B: the base DCF still has equity, the bear case does not.
    result = _run(total_debt=9_000_000_000)

    assert result["valuation_available"] is True
    assert result["dcf"]["bear"] is None
    assert result["dcf"]["base"] is not None and result["dcf"]["base"] > 1.0
    summary = result["valuation_summary"]
    weights = summary["method_weights"]
    assert weights["DCF"] > 0.0
    expected_bear = (
        result["pe_comps"]["bear"] * weights["P/E Comps"]
        + result["ev_ebitda"]["bear"] * weights["EV/EBITDA"]
    ) / (weights["P/E Comps"] + weights["EV/EBITDA"])
    assert result["fair_value_bear"] == pytest.approx(expected_bear)
    bear_cells = [row["bear"] for row in summary["rows"]] + [summary["weighted_avg"]["bear"]]
    assert not any(v in FLOORS for v in bear_cells if v is not None)
    assert summary["weighted_avg"]["implied_value"] not in FLOORS
    assert "Bear DCF excluded: cash flows do not cover net debt in the bear case" in _assumptions(result)
    assert "DCF: bear n/a" in result["method_scenarios_text"]
    # The rest still works with a None bear cell.
    assert result["probability_distribution"]["p25"] == pytest.approx(expected_bear)


def test_negative_bear_ev_ebitda_is_none_not_a_penny():
    # Net debt $19.5B: EBITDA 1.5B x 14 covers it in the base case only.
    result = _run(total_debt=20_000_000_000)

    assert result["valuation_available"] is True
    assert result["ev_ebitda"]["bear"] is None
    assert result["ev_ebitda"]["base"] == pytest.approx(15.0)
    assert result["valuation_summary"]["method_weights"]["EV/EBITDA"] > 0.0
    # Only P/E comps has a bear value left (the DCF is dropped as in T-209).
    assert result["fair_value_bear"] == pytest.approx(result["pe_comps"]["bear"])
    assert "Bear EV/EBITDA excluded" in _assumptions(result)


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
