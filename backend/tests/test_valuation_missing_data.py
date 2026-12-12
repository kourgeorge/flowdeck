"""
Refuse-to-guess tests for calculate_multi_method_valuation (T-58).

Covers three gaps: a missing EBITDA being defaulted to $1 and then getting the
largest method weight, missing statements producing an invented FCF / EBITDA /
14x multiple labelled "reported", and the analyst target price being used as
the current price when the quote call fails.
"""
import json

import pytest

from ai_engine.tradingagents.agents.utils import valuation_tools as vt
from ai_engine.tradingagents.agents.utils.valuation import rates as vt_rates


@pytest.fixture(autouse=True)
def _fixed_market_rates(monkeypatch):
    monkeypatch.setattr(vt_rates, "_fetch_market_rates", lambda: None)


def _statements(fcf=None, operating_cf=None, capex=None, total_debt=1_000_000_000, cash=500_000_000):
    cashflow = {}
    if fcf is not None:
        cashflow["freeCashFlow"] = fcf
    if operating_cf is not None:
        cashflow["operatingCashFlow"] = operating_cf
    if capex is not None:
        cashflow["capitalExpenditure"] = capex
    cashflow["fiscalDateEnding"] = "2025-12-31"
    return {"statements": {
        "balance_sheet": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalDebt": total_debt,
             "cashAndCashEquivalents": cash},
        ], "quarterlyReports": []}},
        "cashflow": {"data": {"annualReports": [cashflow], "quarterlyReports": []}},
        "income_statement": {"data": {"annualReports": [
            {"fiscalDateEnding": "2025-12-31", "totalRevenue": 10_000_000_000,
             "netIncome": 200_000_000},
        ]}},
    }}


def _all_assumptions(result):
    return "\n".join(result["valuation_key_assumptions"])


def test_missing_ebitda_gets_no_weight():
    # The scout's repro: negative FCF, EPS 2 / P/E 20, no EBITDA.
    result = vt.calculate_multi_method_valuation_data(
        ticker="NOEB",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
        },
        statements_payload=_statements(fcf=-50_000_000, operating_cf=100_000_000, capex=-150_000_000),
    )

    assert result["valuation_available"] is True
    weights = result["valuation_summary"]["method_weights"]
    assert weights["EV/EBITDA"] == 0.0
    assert max(weights, key=weights.get) != "EV/EBITDA"
    assert result["ev_ebitda"] == {"bear": None, "base": None, "bull": None}
    assert result["inputs"]["ebitda"] is None
    assert "EV/EBITDA" not in [row["method"] for row in result["valuation_summary"]["rows"]]
    assert "EV/EBITDA excluded" in _all_assumptions(result)


def test_no_statements_and_no_profit_margin_refuses():
    result = vt.calculate_multi_method_valuation_data(
        ticker="NOSTM",
        current_price=40.0,
        fundamentals={"SharesOutstanding": 100_000_000, "EPS": 2.0, "RevenueTTM": 10_000_000_000},
        statements_payload={},
    )

    assert result["valuation_available"] is False
    assert "ProfitMargin" in result["valuation_unavailable_reason"]
    assert result["fair_value_base"] is None


def test_no_statements_with_real_profit_margin_flags_estimates():
    result = vt.calculate_multi_method_valuation_data(
        ticker="MARGIN",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
            "ProfitMargin": 0.10,
            "EBITDA": 1_500_000_000,
        },
        # Balance sheet only (no cash-flow statement): net debt is known, so
        # the valuation proceeds, while FCF still has to be estimated.
        statements_payload={"statements": {
            "balance_sheet": {"data": {"annualReports": [
                {"fiscalDateEnding": "2025-12-31", "totalDebt": 1_000_000_000,
                 "cashAndCashEquivalents": 500_000_000},
            ], "quarterlyReports": []}},
        }},
    )

    assert result["valuation_available"] is True
    text = _all_assumptions(result)
    assert "ESTIMATED FCF" in text
    assert "FCF estimated" in text
    assert "FCF reported" not in text
    assert "default 14.0x" in text
    assert result["inputs"]["fcf_estimated"] is True
    assert result["inputs"]["ev_ebitda_multiple_defaulted"] is True
    assert result["inputs"]["current_fcf"] == pytest.approx(10_000_000_000 * 0.10 * 0.9)
    # Data-quality component reflects the estimates (all-actual data scores 2).
    assert result["valuation_score_breakdown"]["data_quality"] < 2.0


def test_quote_down_refuses_instead_of_using_analyst_target(monkeypatch):
    monkeypatch.setattr(vt, "require_info_service", lambda: None)
    monkeypatch.setattr(vt, "get_quote", lambda ticker: None)
    monkeypatch.setattr(vt, "get_fundamentals_via_service", lambda ticker: {
        "fundamentals": {
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "AnalystTargetPrice": 55.0,
            "ProfitMargin": 0.10,
            "RevenueTTM": 10_000_000_000,
        }
    })
    monkeypatch.setattr(vt, "get_financial_statements", lambda *a, **k: _statements(fcf=500_000_000))
    monkeypatch.setattr(vt, "get_analyst_recommendations", lambda ticker: {})

    out = json.loads(vt.calculate_multi_method_valuation.invoke({"ticker": "QDOWN"}))

    assert out["error"] == "Unable to determine current price for valuation"
    assert out.get("current_price") != 55.0
    assert "fair_value_base" not in out


def test_missing_ebitda_leaves_out_exit_multiple_sensitivity():
    # T-61: EV/EBITDA had 0% weight but the sensitivity table still showed the
    # default 14x exit multiple with a flat "$50.11 to $50.11" range.
    result = vt.calculate_multi_method_valuation_data(
        ticker="NOEB",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
        },
        statements_payload=_statements(fcf=-50_000_000, operating_cf=100_000_000, capex=-150_000_000),
    )

    sensitivity = result["valuation_sensitivity"]
    assert sensitivity["exit_multiple"] is None
    for key in ("fcf_growth_rate", "wacc", "terminal_growth"):
        assert sensitivity[key] is not None


def test_real_ebitda_and_ev_multiple_keep_exit_multiple_row():
    result = vt.calculate_multi_method_valuation_data(
        ticker="REALEB",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
            "EBITDA": 1_500_000_000,
            "EVToEBITDA": 10.0,
        },
        statements_payload=_statements(fcf=500_000_000),
    )

    row = result["valuation_sensitivity"]["exit_multiple"]
    assert row is not None
    assert row["parameter_name"] == "Exit EV/EBITDA Multiple"
    assert row["base_value"] != 14.0
    assert row["fair_value_high"] > row["fair_value_low"]


def test_default_ev_multiple_is_labelled_in_exit_multiple_row():
    result = vt.calculate_multi_method_valuation_data(
        ticker="DEFMUL",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
            "EBITDA": 1_500_000_000,
        },
        statements_payload=_statements(fcf=500_000_000),
    )

    assert result["inputs"]["ev_ebitda_multiple_defaulted"] is True
    row = result["valuation_sensitivity"]["exit_multiple"]
    assert row is not None
    assert "default 14.0x assumption" in row["parameter_name"]


def test_negative_eps_without_forward_pe_drops_pe_comps():
    # T-62, the scout's repro: $40 stock, EPS -1.5, no forward P/E, no EBITDA,
    # negative FCF. P/E used to run on a $0.01 EPS and a 20x default, giving
    # values around $0.22 at a 19% weight that dragged the blend down.
    result = vt.calculate_multi_method_valuation_data(
        ticker="LOSS",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": -1.5,
            "RevenueTTM": 10_000_000_000,
        },
        statements_payload=_statements(fcf=-50_000_000, operating_cf=100_000_000, capex=-150_000_000),
    )

    assert result["valuation_available"] is True
    weights = result["valuation_summary"]["method_weights"]
    assert weights["P/E Comps"] == 0.0
    assert weights["EV/EBITDA"] == 0.0
    assert weights["DCF"] == pytest.approx(1.0)
    assert result["pe_comps"] == {"bear": None, "base": None, "bull": None}
    assert [row["method"] for row in result["valuation_summary"]["rows"]] == ["DCF"]
    assert result["fair_value_base"] == pytest.approx(result["dcf"]["base"])
    assert result["inputs"]["eps"] == -1.5
    text = _all_assumptions(result)
    assert "P/E Comps excluded" in text
    assert "left out" in text
    assert "Forward EPS used for P/E comps: 0.01" not in text
    assert "P/E Comps: n/a" in result["method_scenarios_text"]


def test_positive_eps_keeps_pe_comps():
    result = vt.calculate_multi_method_valuation_data(
        ticker="PROFIT",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
        },
        statements_payload=_statements(fcf=500_000_000),
    )

    assert result["valuation_summary"]["method_weights"]["P/E Comps"] > 0.0
    assert all(v is not None and v > 1.0 for v in result["pe_comps"].values())
    assert "P/E Comps" in [row["method"] for row in result["valuation_summary"]["rows"]]
    assert "P/E Comps excluded" not in _all_assumptions(result)
    assert result["inputs"]["pe_multiple_defaulted"] is False


def test_negative_eps_with_forward_pe_keeps_pe_comps():
    # A loss-maker with a real forward P/E still has usable forward earnings.
    result = vt.calculate_multi_method_valuation_data(
        ticker="TURN",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": -1.5,
            "ForwardPE": 25.0,
            "RevenueTTM": 10_000_000_000,
        },
        statements_payload=_statements(fcf=500_000_000),
    )

    assert result["valuation_summary"]["method_weights"]["P/E Comps"] > 0.0
    assert result["pe_comps"]["base"] == pytest.approx(40.0)
    assert "P/E Comps excluded" not in _all_assumptions(result)


def test_no_pe_no_ebitda_and_floored_dcf_refuses():
    result = vt.calculate_multi_method_valuation_data(
        ticker="BROKE",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": -1.5,
            "RevenueTTM": 10_000_000,
        },
        statements_payload=_statements(fcf=-50_000_000, operating_cf=-40_000_000, capex=-10_000_000),
    )

    assert result["valuation_available"] is False
    assert "EPS" in result["valuation_unavailable_reason"]
    assert result["fair_value_base"] is None


def test_floored_dcf_gets_no_weight():
    # T-209, the scout's repro: $20B debt swamps the cash flows, so the DCF has
    # no positive equity value and sat on its $1.00 floor at a 16% weight,
    # dragging fair value from the P/E comps $43.20 down to $36.42.
    result = vt.calculate_multi_method_valuation_data(
        ticker="DEBT",
        current_price=40.0,
        fundamentals={
            "SharesOutstanding": 100_000_000,
            "EPS": 2.0,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
        },
        statements_payload=_statements(
            fcf=-200_000_000, total_debt=20_000_000_000, cash=500_000_000
        ),
    )

    assert result["valuation_available"] is True
    weights = result["valuation_summary"]["method_weights"]
    assert weights["DCF"] == 0.0
    assert weights["P/E Comps"] == pytest.approx(1.0)
    assert result["dcf"] == {"bear": None, "base": None, "bull": None}
    assert result["pe_comps"]["base"] == pytest.approx(43.2)
    assert result["fair_value_base"] == pytest.approx(result["pe_comps"]["base"])
    assert "DCF" not in [row["method"] for row in result["valuation_summary"]["rows"]]
    assert "DCF excluded" in _all_assumptions(result)
    assert "DCF: n/a" in result["method_scenarios_text"]
    # Only P/E comps is left, so the T-192 one-method rule applies.
    assert result["valuation_conviction"] == "low"
    # DCF inputs no longer move fair value, so their sensitivity rows go.
    sensitivity = result["valuation_sensitivity"]
    assert sensitivity["fcf_growth_rate"] is None
    assert sensitivity["wacc"] is None
    assert sensitivity["terminal_growth"] is None
    assert result["valuation_bridge"]["growth_premium"] == 0.0


def test_small_positive_dcf_is_kept():
    # A penny stock with a real (positive) DCF equity value must keep its DCF:
    # ~$0.8B equity over 1.6B shares is about $0.50 a share, under the $1
    # floor, but it is a real value, not "no equity left".
    result = vt.calculate_multi_method_valuation_data(
        ticker="PENNY",
        current_price=0.4,
        fundamentals={
            "SharesOutstanding": 1_600_000_000,
            "EPS": 0.02,
            "TrailingPE": 20.0,
            "RevenueTTM": 10_000_000_000,
        },
        statements_payload=_statements(fcf=50_000_000, total_debt=0, cash=0),
    )

    assert result["valuation_available"] is True
    assert result["valuation_summary"]["method_weights"]["DCF"] > 0.0
    assert all(v is not None for v in result["dcf"].values())
    assert "DCF" in [row["method"] for row in result["valuation_summary"]["rows"]]
    assert "DCF excluded" not in _all_assumptions(result)
    assert result["valuation_sensitivity"]["fcf_growth_rate"] is not None


_CAPEX_FUNDAMENTALS = {
    "SharesOutstanding": 100_000_000,
    "EPS": 2.0,
    "TrailingPE": 20.0,
    "RevenueTTM": 10_000_000_000,
    "EBITDA": 1_500_000_000,
}


def test_missing_capex_is_not_treated_as_zero():
    # T-199: op CF reported, no capex and no FCF row. Before the fix FCF became
    # all 800M of op CF (DCF base 147.41 for a $40 stock, labelled "reported").
    with_margin = vt.calculate_multi_method_valuation_data(
        ticker="NOCAPEX",
        current_price=40.0,
        fundamentals={**_CAPEX_FUNDAMENTALS, "ProfitMargin": 0.04},
        statements_payload=_statements(operating_cf=800_000_000),
    )

    assert with_margin["valuation_available"] is True
    inputs = with_margin["inputs"]
    assert inputs["current_fcf"] != pytest.approx(800_000_000)
    assert inputs["current_fcf"] == pytest.approx(10_000_000_000 * 0.04 * 0.9)
    assert inputs["fcf_estimated"] is True
    assert inputs["capex"] is None
    assert inputs["operating_cash_flow"] == pytest.approx(800_000_000)
    text = _all_assumptions(with_margin)
    assert "ESTIMATED FCF" in text
    assert "FCF estimated" in text
    assert "FCF reported" not in text

    no_margin = vt.calculate_multi_method_valuation_data(
        ticker="NOCAPEX",
        current_price=40.0,
        fundamentals=_CAPEX_FUNDAMENTALS,
        statements_payload=_statements(operating_cf=800_000_000),
    )

    assert no_margin["valuation_available"] is False
    assert no_margin["fair_value_base"] is None


def test_missing_capex_uses_quarterly_op_cf_minus_capex():
    payload = _statements(operating_cf=800_000_000)
    payload["statements"]["cashflow"]["data"]["quarterlyReports"] = [
        {"fiscalDateEnding": f"2025-{m:02d}-28", "operatingCashFlow": 200_000_000,
         "capitalExpenditure": -75_000_000}
        for m in (12, 9, 6, 3)
    ]

    result = vt.calculate_multi_method_valuation_data(
        ticker="QCAPEX",
        current_price=40.0,
        fundamentals=_CAPEX_FUNDAMENTALS,
        statements_payload=payload,
    )

    assert result["valuation_available"] is True
    assert result["inputs"]["current_fcf"] == pytest.approx(500_000_000)
    assert result["inputs"]["fcf_estimated"] is False
    assert result["inputs"]["capex"] is None


def test_all_reported_op_cf_and_capex_is_unchanged():
    # Values pinned from the code before T-199, so the fix can't shift the
    # normal case where both op CF and capex are reported.
    result = vt.calculate_multi_method_valuation_data(
        ticker="FULL",
        current_price=40.0,
        fundamentals=_CAPEX_FUNDAMENTALS,
        statements_payload=_statements(operating_cf=800_000_000, capex=-300_000_000),
    )

    assert result["valuation_available"] is True
    assert result["inputs"]["current_fcf"] == pytest.approx(500_000_000)
    assert result["inputs"]["capex"] == pytest.approx(300_000_000)
    assert result["inputs"]["fcf_estimated"] is False
    assert result["dcf"]["base"] == pytest.approx(90.25657389236807)
    assert result["fair_value_base"] == pytest.approx(116.97765231465569)
    assert "FCF reported" in _all_assumptions(result)


def _alpha_vantage_statements(operating_cf, capex):
    # Alpha Vantage (a cash-flow fallback vendor) spells these operatingCashflow /
    # capitalExpenditures and has no freeCashFlow row.
    payload = _statements()
    payload["statements"]["cashflow"]["data"]["annualReports"] = [
        {"fiscalDateEnding": "2025-12-31", "operatingCashflow": operating_cf,
         "capitalExpenditures": capex},
    ]
    return payload


def test_alpha_vantage_cashflow_names_give_reported_fcf():
    # T-200: the valuation read only the yfinance names, so Alpha Vantage cash
    # flow fell through to the ProfitMargin estimate (or a refusal).
    result = vt.calculate_multi_method_valuation_data(
        ticker="AVCF",
        current_price=40.0,
        fundamentals={**_CAPEX_FUNDAMENTALS, "ProfitMargin": 0.04},
        statements_payload=_alpha_vantage_statements(800_000_000, 300_000_000),
    )

    assert result["valuation_available"] is True
    assert result["inputs"]["current_fcf"] == pytest.approx(500_000_000)
    assert result["inputs"]["fcf_estimated"] is False
    assert result["inputs"]["operating_cash_flow"] == pytest.approx(800_000_000)
    assert result["inputs"]["capex"] == pytest.approx(300_000_000)
    assert "ESTIMATED FCF" not in _all_assumptions(result)


@pytest.mark.parametrize("payload, expected_source", [
    (_statements(operating_cf=800_000_000, capex=-300_000_000), "annual_operating_cf_minus_capex"),
    (_alpha_vantage_statements(800_000_000, 300_000_000), "annual_operating_cf_minus_capex"),
    (_statements(fcf=450_000_000, operating_cf=800_000_000, capex=-300_000_000), "annual_freeCashFlow"),
])
def test_valuation_and_dcf_inputs_agree_on_current_fcf(monkeypatch, payload, expected_source):
    valuation = vt.calculate_multi_method_valuation_data(
        ticker="SAME",
        current_price=40.0,
        fundamentals=_CAPEX_FUNDAMENTALS,
        statements_payload=payload,
    )

    statements = payload["statements"]

    def fake_statements(ticker, statement_type, freq, **_kw):
        # Mimics the backend since T-318: only the asked-for freq's list(s) come back.
        keys = {"annual": ["annualReports"], "quarterly": ["quarterlyReports"],
                "both": ["annualReports", "quarterlyReports"]}[freq]
        data = statements.get(statement_type, {}).get("data", {})
        return {"statements": {statement_type: {"data": {k: data.get(k, []) for k in keys}}}}

    monkeypatch.setattr(vt, "require_info_service", lambda: None)
    monkeypatch.setattr(vt, "get_fundamentals_via_service", lambda t: json.dumps(
        {"ticker": "SAME", "date": "2026-01-02", "fundamentals": _CAPEX_FUNDAMENTALS}))
    monkeypatch.setattr(vt, "get_financial_statements", fake_statements)
    dcf = json.loads(vt.get_dcf_inputs.invoke({"ticker": "SAME"}))

    assert valuation["inputs"]["fcf_estimated"] is False
    assert dcf["dcf_inputs"]["current_fcf"] == pytest.approx(valuation["inputs"]["current_fcf"])
    assert dcf["data_sources"]["current_fcf"] == [expected_source]


def test_get_statements_always_asks_for_outage_errors(monkeypatch):
    # T-268 dropped the signature check that left the flag off for fakes that
    # did not take it; the flag must now reach every stand-in unconditionally.
    seen = []

    def fake_statements(ticker, statement_type, freq, **kw):
        seen.append(kw)
        return {}

    monkeypatch.setattr(vt, "get_financial_statements", fake_statements)
    vt._get_statements("ABC", "cashflow", "annual")
    assert seen == [{"raise_on_outage": True}]


@pytest.mark.parametrize("tool", ["calculate_multi_method_valuation", "get_dcf_inputs", "get_wacc_inputs"])
def test_each_valuation_fetches_each_statement_type_once(monkeypatch, tool):
    # T-327: these tools used to ask for annual and quarterly separately and merge
    # them, so each valuation hit Yahoo twice and cached two copies; freq=both
    # returns both lists in one call.
    calls = []

    def fake_statements(ticker, statement_type, freq, **_kw):
        calls.append((statement_type, freq))
        return _statements(fcf=500_000_000)

    monkeypatch.setattr(vt, "require_info_service", lambda: None)
    monkeypatch.setattr(vt, "get_fundamentals_via_service", lambda t: json.dumps(
        {"ticker": "ONCE", "date": "2026-01-02", "fundamentals": _CAPEX_FUNDAMENTALS}))
    monkeypatch.setattr(vt, "get_quote", lambda t: {"current_price": 40.0})
    monkeypatch.setattr(vt, "get_analyst_recommendations", lambda t, **_kw: {})
    monkeypatch.setattr(vt, "get_financial_statements", fake_statements)

    getattr(vt, tool).invoke({"ticker": "ONCE"})

    types = [statement_type for statement_type, _ in calls]
    assert calls and len(types) == len(set(types)), calls
    if tool == "calculate_multi_method_valuation":
        assert calls == [("all", "both")]
