import json
import math

import pytest

from ai_engine.tradingagents.agents.trader import trader as trader_mod
from ai_engine.tradingagents.agents.trader.trader import (
    TpsEntry,
    TpsPlan,
    TpsRisk,
    TpsTakeProfit,
    TraderOutput,
    create_trader,
)


class _FakeStructured:
    def __init__(self, output):
        self._output = output

    def invoke(self, messages, config=None):
        return self._output


class _FakeLLM:
    """Stands in for a chat model: its structured output always returns a fixed TraderOutput."""

    def __init__(self, output):
        self._output = output
        self.messages = None

    def with_structured_output(self, schema, **kwargs):
        outer = self

        class _Capture(_FakeStructured):
            def invoke(self, messages, config=None):
                outer.messages = messages
                return outer._output

        return _Capture(self._output)

    def invoke(self, messages):  # pragma: no cover - fallback path should not run
        raise AssertionError("structured output path should have been used")


def _output(entry=150.0, stop=140.0, tp1="165 sell 50%", side="long", rec="BUY"):
    return TraderOutput(
        trader_investment_plan="Buy on strength with a tight stop.",
        recommendation=rec,
        tps_plan=TpsPlan(
            instrument="ACME",
            timeframe="1D",
            side=side,
            entry=TpsEntry(near=entry),
            risk=TpsRisk(max_loss="1%", stop=stop),
            take_profit=TpsTakeProfit(tp1=tp1),
        ),
        key_takeaways=["Momentum is improving."],
    )


def _run(monkeypatch, output, quote=None, quote_error=None, ticker="ACME", manager_rec=None):
    monkeypatch.setattr(trader_mod, "require_info_service", lambda: None)

    def fake_get_quote(ticker):
        if quote_error is not None:
            raise quote_error
        return quote

    monkeypatch.setattr(trader_mod, "get_quote", fake_get_quote)
    llm = _FakeLLM(output)
    node = create_trader(llm)
    state = {
        "company_of_interest": ticker,
        "investment_plan": "The team favours a long position.",
        "events_report": "",
    }
    if manager_rec is not None:
        state["recommendation"] = manager_rec
    return node(state), llm


def _step_extra(out):
    return out["report_steps_by_report"]["trader_investment_plan"][0]["extra"]


def test_coherent_long_plan_with_live_price_is_published(monkeypatch):
    out, llm = _run(
        monkeypatch,
        _output(),
        quote={"current_price": 151.0, "currency": "USD"},
    )
    plan = json.loads(out["trader_tps_plan"])
    assert plan["side"] == "long"
    assert plan["entry"]["near"] == 150.0
    assert plan["risk"]["stop"] == 140.0
    assert plan["take_profit"]["tp1"] == "165 sell 50%"
    assert out["trader_recommendation"] == "BUY"
    assert "withheld" not in out["trader_investment_plan"].lower()
    assert not any("withheld" in t.lower() for t in out["trader_key_takeaways"])
    assert "CURRENT MARKET PRICE: 151 USD" in llm.messages[1]["content"]
    assert _step_extra(out)["tps_sanity_warnings"] is None


@pytest.mark.parametrize(
    "quote, quote_error",
    [
        (None, RuntimeError("info service down")),
        ({"current_price": math.nan, "currency": "USD"}, None),
        ({"current_price": 0, "currency": "USD"}, None),
        ({"current_price": -5, "currency": "USD"}, None),
        ({"current_price": None}, None),
    ],
    ids=["quote_down", "nan", "zero", "negative", "missing"],
)
def test_no_live_price_withholds_plan(monkeypatch, quote, quote_error):
    out, llm = _run(monkeypatch, _output(), quote=quote, quote_error=quote_error)
    assert not out["trader_tps_plan"]
    assert out["trader_recommendation"] == "BUY"
    assert "Trade plan withheld: no live price" in out["trader_investment_plan"]
    assert any("Trade plan withheld" in t for t in out["trader_key_takeaways"])
    prompt = llm.messages[1]["content"]
    assert "CURRENT MARKET PRICE: unavailable" in prompt
    assert "nan" not in prompt.split("CURRENT MARKET PRICE:")[1].split("\n")[0]
    extra = _step_extra(out)
    assert extra["tps_plan"] is None
    assert extra["current_price"] is None
    assert "no live price" in extra["tps_withheld_reason"]


def test_incoherent_long_plan_is_withheld_with_both_reasons(monkeypatch):
    out, _ = _run(
        monkeypatch,
        _output(entry=150.0, stop=160.0, tp1="140 sell 50%"),
        quote={"current_price": 151.0, "currency": "USD"},
    )
    assert not out["trader_tps_plan"]
    assert out["trader_recommendation"] == "BUY"
    report = out["trader_investment_plan"]
    assert "Trade plan withheld:" in report
    assert "long stop 160 is not below entry 150" in report
    assert "long take-profit tp1 140 is not above entry 150" in report
    extra = _step_extra(out)
    assert extra["tps_plan"] is None
    assert len(extra["tps_sanity_warnings"]) == 2
    # The narrative the LLM wrote is kept; only the plan is held back.
    assert report.startswith("Buy on strength with a tight stop.")


def test_text_entry_with_backwards_levels_is_checked_against_live_price(monkeypatch):
    # "at market" has no number, so the checks used to be skipped and this plan
    # (stop far above the price, target far below) was published.
    out, _ = _run(
        monkeypatch,
        _output(entry="at market", stop=500.0, tp1="20 sell 50%"),
        quote={"current_price": 150.0, "currency": "USD"},
    )
    assert not out["trader_tps_plan"]
    report = out["trader_investment_plan"]
    assert "Trade plan withheld:" in report
    assert "long stop 500 is not below entry 150" in report
    assert "long take-profit tp1 20 is not above entry 150" in report
    assert _step_extra(out)["tps_withheld_reason"]


def test_text_entry_with_sane_levels_is_published(monkeypatch):
    out, _ = _run(
        monkeypatch,
        _output(entry="at market", stop=140.0, tp1="165 sell 50%"),
        quote={"current_price": 150.0, "currency": "USD"},
    )
    plan = json.loads(out["trader_tps_plan"])
    assert plan["entry"]["near"] == "at market"
    assert "withheld" not in out["trader_investment_plan"].lower()
    assert _step_extra(out)["tps_sanity_warnings"] is None


@pytest.mark.parametrize("stop", [math.nan, 0.0, -10.0, math.inf], ids=["nan", "zero", "negative", "inf"])
def test_unusable_stop_is_withheld(monkeypatch, stop):
    out, _ = _run(
        monkeypatch,
        _output(entry=150.0, stop=stop),
        quote={"current_price": 151.0, "currency": "USD"},
    )
    assert not out["trader_tps_plan"]
    assert "stop is not a positive price" in out["trader_investment_plan"]


def test_unusable_tp1_is_withheld(monkeypatch):
    out, _ = _run(
        monkeypatch,
        _output(entry=150.0, stop=140.0, tp1="0 sell 50%"),
        quote={"current_price": 151.0, "currency": "USD"},
    )
    assert not out["trader_tps_plan"]
    assert "take-profit tp1 is not a positive price" in out["trader_investment_plan"]


def test_text_entry_without_live_price_is_withheld(monkeypatch):
    out, _ = _run(
        monkeypatch,
        _output(entry="at market", stop=140.0, tp1="165 sell 50%"),
        quote_error=RuntimeError("info service down"),
    )
    assert not out["trader_tps_plan"]
    report = out["trader_investment_plan"]
    assert "no live price" in report
    assert "entry has no price level" in report


@pytest.mark.parametrize("entry", ["0", 0.0, "-150"], ids=["zero-text", "zero", "negative"])
def test_zero_or_negative_entry_is_not_replaced_by_live_price(monkeypatch, entry):
    # Only an entry with no number means "at market"; a 0 or negative entry is a broken
    # level and must stay withheld even when a live price is available.
    out, _ = _run(
        monkeypatch,
        _output(entry=entry, stop=140.0, tp1="165 sell 50%"),
        quote={"current_price": 150.0, "currency": "USD"},
    )
    assert not out["trader_tps_plan"]
    assert "entry is not a positive price" in out["trader_investment_plan"]


def _bkng_plan(entry, stop, tp1, side="long"):
    return TpsPlan(
        instrument="BKNG",
        timeframe="1D",
        side=side,
        entry=TpsEntry(near=entry),
        risk=TpsRisk(max_loss="1%", stop=stop),
        take_profit=TpsTakeProfit(tp1=tp1),
    )


def test_tps_sanity_reads_thousands_separator(monkeypatch):
    # "5,120.00" used to read as 5.0, so every stock over $999 had its plan withheld
    # (stop 4900 "not below entry 5", tp1 "5,600" read as 5).
    plan = _bkng_plan(entry="5,120.00 ±1%", stop=4900.0, tp1="5,600 sell 50%")
    assert trader_mod._tps_sanity_warnings(plan, 5130.0) == []

    out, _ = _run(
        monkeypatch,
        TraderOutput(
            trader_investment_plan="Buy on strength with a tight stop.",
            recommendation="BUY",
            tps_plan=plan,
            key_takeaways=["Momentum is improving."],
        ),
        quote={"current_price": 5130.0, "currency": "USD"},
        ticker="BKNG",
    )
    published = json.loads(out["trader_tps_plan"])
    # The published text is left exactly as the model wrote it.
    assert published["entry"]["near"] == "5,120.00 ±1%"
    assert published["take_profit"]["tp1"] == "5,600 sell 50%"
    assert _step_extra(out)["tps_sanity_warnings"] is None


def test_tps_sanity_tp1_skips_percent():
    # "sell 50% at 640.64" used to read the 50 as the target price.
    plan = _bkng_plan(entry=600.0, stop=580.0, tp1="sell 50% at 640.64")
    assert trader_mod._tps_sanity_warnings(plan, 601.0) == []


def test_tps_sanity_percent_only_tp1_has_no_price():
    # With only a percentage there is no price left, so the plan is still refused.
    plan = _bkng_plan(entry=600.0, stop=580.0, tp1="sell 50%")
    assert any("tp1 is not a positive price" in w for w in trader_mod._tps_sanity_warnings(plan, 601.0))


@pytest.mark.parametrize(
    "text",
    [
        "TP1: 165",
        "Target 1 @ 165",
        "sell 1/3 at 165",
        "2R target 165",
        "TP1 (1.5R): 165",
        "$165 (sell half)",
    ],
)
def test_leading_float_reads_common_take_profit_wording(text):
    # These used to read as 1 or 2 (the label, the fraction or the R multiple).
    assert trader_mod._leading_float(text) == 165.0


def test_leading_float_still_reads_plain_and_thousands_prices():
    assert trader_mod._leading_float("165.00 sell 50%") == 165.0
    assert trader_mod._leading_float("5,600 sell 50%") == 5600.0
    assert trader_mod._leading_float("sell 50% at 5,600.50") == 5600.5
    assert trader_mod._leading_float("2x ATR") is None
    assert trader_mod._leading_float("2 x ATR") is None
    assert trader_mod._leading_float("sell 1/3") is None


def test_tps_sanity_long_tp1_sell_fraction_at_price_passes():
    # "sell 1/3 at 165" used to read as 1 and withhold a sound long plan.
    plan = _bkng_plan(entry=150.0, stop=140.0, tp1="sell 1/3 at 165")
    assert trader_mod._tps_sanity_warnings(plan, 150.0) == []


def test_tps_sanity_short_tp1_above_entry_is_withheld():
    # "TP1: 165" used to read as 1, which is below entry, so a short whose target is
    # above its entry passed silently.
    plan = _bkng_plan(entry=150.0, stop=160.0, tp1="TP1: 165", side="short")
    warnings = trader_mod._tps_sanity_warnings(plan, 150.0)
    assert any("short take-profit tp1 165 is not below entry 150" in w for w in warnings)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("165.00 sell 50%, move stop to breakeven at 150", 165.0),
        ("165 sell 50%, rest at 180", 165.0),
        ("165 sell half at 170", 165.0),
        ("Entry 150 (buy 100 shares at 151)", 150.0),
        ("165.5 x 100 shares", 165.5),
        ("sell 100 shares at 165", 165.0),
    ],
)
def test_leading_float_price_written_first_beats_a_later_at(text, expected):
    # The schema asks for the price first and the rule after it; an "at X" inside the
    # rule (breakeven stop, where the rest goes) must not replace that price.
    assert trader_mod._leading_float(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("sell half at 165 and move stop to breakeven at 150", 165.0),
        ("target 165 then stop at 150", 165.0),
        ("sell half @ 165 / rest @ 180", 165.0),
        ("sell 1/3 at 165 then trail stop at 148", 165.0),
        ("sell 1/3 at 165 and 2/3 at 180", 165.0),
    ],
)
def test_leading_float_first_price_beats_a_later_at_in_the_rule(text, expected):
    # Once the first price is found (after "at" or as a plain number), a later "at X"
    # is the stop or the next target, not tp1.
    assert trader_mod._leading_float(text) == expected


@pytest.mark.parametrize(
    "tp1",
    ["sell half at 165 and move stop to breakeven at 150", "target 165 then stop at 150"],
)
def test_tps_sanity_long_first_price_with_later_stop_at_passes(tp1):
    plan = _bkng_plan(entry=150.0, stop=140.0, tp1=tp1)
    assert trader_mod._tps_sanity_warnings(plan, 150.0) == []


def test_tps_sanity_long_price_first_with_breakeven_at_passes():
    plan = _bkng_plan(entry=150.0, stop=140.0, tp1="165.00 sell 50%, move stop to breakeven at 150")
    assert trader_mod._tps_sanity_warnings(plan, 150.0) == []


@pytest.mark.parametrize(
    "text, expected",
    [
        ("165/170", 165.0),
        ("165 / 175 / 190", 165.0),
        ("135/130", 135.0),
        ("148.50/149.00", 148.5),
        ("100/102", 100.0),
        ("sell 1/3 at 165", 165.0),
        ("sell 2/3 at 165", 165.0),
    ],
)
def test_leading_float_slash_list_of_prices_reads_first_price(text, expected):
    # Only a small whole-number fraction with the smaller number first (1/3) is a
    # portion to sell; "165/170" is a list of targets and must not read as None.
    assert trader_mod._leading_float(text) == expected


@pytest.mark.parametrize(
    "side, stop, tp1",
    [("long", 140.0, "165/170"), ("long", 140.0, "165 / 175 / 190"), ("short", 160.0, "135/130")],
)
def test_tps_sanity_slash_list_of_targets_passes(side, stop, tp1):
    plan = _bkng_plan(entry=150.0, stop=stop, tp1=tp1, side=side)
    assert trader_mod._tps_sanity_warnings(plan, 150.0) == []


def test_tps_sanity_entry_band_keeps_stale_entry_warning():
    plan = _bkng_plan(entry="100/102", stop=90.0, tp1="120")
    warnings = trader_mod._tps_sanity_warnings(plan, 150.0)
    assert any("entry 100 is 33% from current price 150" in w for w in warnings)


@pytest.mark.parametrize(
    "rec,side,stop,tp1,reason",
    [
        ("SELL", "long", 140.0, "165", "plan side long contradicts SELL"),
        ("BUY", "short", 160.0, "135", "plan side short contradicts BUY"),
    ],
)
def test_plan_side_contradicting_call_is_withheld(monkeypatch, rec, side, stop, tp1, reason):
    out, _ = _run(
        monkeypatch,
        _output(entry=150.0, stop=stop, tp1=tp1, side=side, rec=rec),
        quote={"current_price": 150.0, "currency": "USD"},
    )
    assert not out["trader_tps_plan"]
    assert f"Trade plan withheld: {reason}" in out["trader_investment_plan"]
    assert _step_extra(out)["tps_sanity_warnings"] == [reason]


@pytest.mark.parametrize(
    "rec,side,stop,tp1",
    [
        ("BUY", "long", 140.0, "165"),
        ("SELL", "short", 160.0, "135"),
        ("HOLD", "long", 140.0, "165"),
    ],
)
def test_plan_side_matching_call_is_published(monkeypatch, rec, side, stop, tp1):
    out, _ = _run(
        monkeypatch,
        _output(entry=150.0, stop=stop, tp1=tp1, side=side, rec=rec),
        quote={"current_price": 150.0, "currency": "USD"},
    )
    assert json.loads(out["trader_tps_plan"])["side"] == side
    assert "withheld" not in out["trader_investment_plan"].lower()
    assert _step_extra(out)["tps_sanity_warnings"] is None


def test_plan_for_another_ticker_is_withheld(monkeypatch):
    output = _output()
    output.tps_plan.instrument = "MSFT"
    out, _ = _run(monkeypatch, output, quote={"current_price": 150.0, "currency": "USD"})
    assert not out["trader_tps_plan"]
    assert "Trade plan withheld: plan is for MSFT, not ACME" in out["trader_investment_plan"]


def test_plan_instrument_is_compared_trimmed_and_uppercased():
    plan = _bkng_plan(entry=150.0, stop=140.0, tp1="165")
    plan.instrument = " bkng "
    assert trader_mod._tps_sanity_warnings(plan, 150.0, "BUY", "BKNG") == []


@pytest.mark.parametrize(
    "report_ticker, plan_ticker",
    [
        ("BRK-B", "BRK.B"),
        ("BRK-B", "BRK/B"),
        ("BRK-B", "BRK B"),
        ("LUMI.TA", "LUMI"),
        ("BTC-USD", "BTC"),
        ("BTC-USD", "BTC/USD"),
        ("CL=F", "CL"),
        ("EURUSD=X", "EURUSD"),
        ("VOD.L", "VOD"),
        ("^N225", "N225"),
        ("^GSPC", "GSPC"),
        ("AAPL", "$AAPL"),
        ("AAPL", "NASDAQ:AAPL"),
        ("AAPL", "AAPL US"),
    ],
)
def test_punctuated_ticker_counts_as_report_ticker(monkeypatch, report_ticker, plan_ticker):
    # T-461 withheld sound plans when the model wrote the symbol its own way
    # (BRK.B for Yahoo's BRK-B, LUMI for LUMI.TA, $AAPL / NASDAQ:AAPL for AAPL).
    output = _output()
    output.tps_plan.instrument = plan_ticker
    out, _ = _run(
        monkeypatch,
        output,
        quote={"current_price": 150.0, "currency": "USD"},
        ticker=report_ticker,
    )
    assert out["trader_tps_plan"], out["trader_investment_plan"]
    assert json.loads(out["trader_tps_plan"])["instrument"] == report_ticker


@pytest.mark.parametrize(
    "report_ticker, plan_ticker",
    [("ACME", "MSFT"), ("BRK-B", "BRK.A"), ("ACME", ""), ("ACME", "   ")],
)
def test_really_different_ticker_is_still_withheld(monkeypatch, report_ticker, plan_ticker):
    output = _output()
    output.tps_plan.instrument = plan_ticker
    out, _ = _run(
        monkeypatch,
        output,
        quote={"current_price": 150.0, "currency": "USD"},
        ticker=report_ticker,
    )
    assert not out["trader_tps_plan"]
    assert "Trade plan withheld: plan is for" in out["trader_investment_plan"]


def test_prompt_names_the_exact_ticker(monkeypatch):
    _, llm = _run(
        monkeypatch,
        _output(),
        quote={"current_price": 150.0, "currency": "USD"},
        ticker="ACME",
    )
    assert "instrument: exactly 'ACME'" in llm.messages[0]["content"]


def test_long_plan_against_research_manager_sell_is_withheld(monkeypatch):
    # The Research Manager's SELL is the headline users see; a Trader that flipped to BUY
    # used to get its long plan published right next to it.
    out, _ = _run(
        monkeypatch,
        _output(rec="BUY", side="long"),
        quote={"current_price": 150.0, "currency": "USD"},
        manager_rec="SELL",
    )
    reason = "plan side long contradicts the Research Manager's SELL"
    assert not out["trader_tps_plan"]
    assert f"Trade plan withheld: {reason}" in out["trader_investment_plan"]
    assert _step_extra(out)["tps_sanity_warnings"] == [reason]


def test_short_plan_against_research_manager_buy_is_withheld(monkeypatch):
    out, _ = _run(
        monkeypatch,
        _output(rec="SELL", side="short", stop=160.0, tp1="135"),
        quote={"current_price": 150.0, "currency": "USD"},
        manager_rec="BUY",
    )
    reason = "plan side short contradicts the Research Manager's BUY"
    assert not out["trader_tps_plan"]
    assert _step_extra(out)["tps_sanity_warnings"] == [reason]


@pytest.mark.parametrize("manager_rec", ["BUY", "HOLD", "hold "])
def test_long_plan_with_research_manager_buy_or_hold_is_published(monkeypatch, manager_rec):
    out, _ = _run(
        monkeypatch,
        _output(rec="BUY", side="long"),
        quote={"current_price": 150.0, "currency": "USD"},
        manager_rec=manager_rec,
    )
    assert json.loads(out["trader_tps_plan"])["side"] == "long"
    assert "withheld" not in out["trader_investment_plan"].lower()
    assert _step_extra(out)["tps_sanity_warnings"] is None


def test_trader_own_call_is_still_checked_with_research_manager_present(monkeypatch):
    out, _ = _run(
        monkeypatch,
        _output(rec="SELL", side="long"),
        quote={"current_price": 150.0, "currency": "USD"},
        manager_rec="HOLD",
    )
    assert not out["trader_tps_plan"]
    assert _step_extra(out)["tps_sanity_warnings"] == ["plan side long contradicts SELL"]


def test_both_calls_against_plan_side_give_both_warnings_trader_first():
    plan = _bkng_plan(entry=150.0, stop=140.0, tp1="165", side="long")
    warnings = trader_mod._tps_sanity_warnings(
        plan, 150.0, recommendation=" sell", manager_recommendation="Sell"
    )
    assert warnings[:2] == [
        "plan side long contradicts SELL",
        "plan side long contradicts the Research Manager's SELL",
    ]


@pytest.mark.parametrize("manager_rec", ["BUY", "SELL", "HOLD"])
def test_prompt_contains_research_manager_call(monkeypatch, manager_rec):
    _, llm = _run(
        monkeypatch,
        _output(),
        quote={"current_price": 150.0, "currency": "USD"},
        manager_rec=manager_rec,
    )
    assert (
        f"Research Manager's call: {manager_rec}; build the plan for this call."
        in llm.messages[1]["content"]
    )


def test_prompt_omits_research_manager_call_when_missing(monkeypatch):
    _, llm = _run(monkeypatch, _output(), quote={"current_price": 150.0, "currency": "USD"})
    assert "Research Manager's call" not in llm.messages[1]["content"]


# _tps_to_json is the JSON the UI shows; these pin it byte for byte so a change in
# how it is built (hand-copied fields vs model_dump) cannot reorder or drop keys.
def test_tps_to_json_with_every_optional_field_set():
    plan = TpsPlan(
        instrument="MELI",
        timeframe="1D",
        side="long",
        entry=TpsEntry(near="1,950.00 ±1%", scale="40/30/30", confirm=["close > ma50", "rsi < 70 é"]),
        risk=TpsRisk(max_loss="1%", stop=1850.5, max_position="5%", invalidate="close < 1850 for 2d -> exit"),
        take_profit=TpsTakeProfit(tp1="2100 sell 50%", trail="4%"),
        vol_guard="atr20 > 1.5x avg -> reduce 30%",
        add_if="macd bull -> max_position 7%",
    )
    assert trader_mod._tps_to_json(plan) == (
        '{\n'
        '  "instrument": "MELI",\n'
        '  "timeframe": "1D",\n'
        '  "side": "long",\n'
        '  "entry": {\n'
        '    "near": "1,950.00 ±1%",\n'
        '    "scale": "40/30/30",\n'
        '    "confirm": [\n'
        '      "close > ma50",\n'
        '      "rsi < 70 é"\n'
        '    ]\n'
        '  },\n'
        '  "risk": {\n'
        '    "max_loss": "1%",\n'
        '    "stop": 1850.5,\n'
        '    "max_position": "5%",\n'
        '    "invalidate": "close < 1850 for 2d -> exit"\n'
        '  },\n'
        '  "take_profit": {\n'
        '    "tp1": "2100 sell 50%",\n'
        '    "trail": "4%"\n'
        '  },\n'
        '  "vol_guard": "atr20 > 1.5x avg -> reduce 30%",\n'
        '  "add_if": "macd bull -> max_position 7%"\n'
        '}'
    )


def test_tps_to_json_drops_empty_confirm_and_empty_take_profit():
    plan = TpsPlan(
        instrument="ACME",
        timeframe="1D",
        side="short",
        entry=TpsEntry(near=150.0, confirm=[]),
        risk=TpsRisk(max_loss="1%", stop=160.0),
        take_profit=TpsTakeProfit(),
    )
    assert trader_mod._tps_to_json(plan) == (
        '{\n'
        '  "instrument": "ACME",\n'
        '  "timeframe": "1D",\n'
        '  "side": "short",\n'
        '  "entry": {\n'
        '    "near": 150.0\n'
        '  },\n'
        '  "risk": {\n'
        '    "max_loss": "1%",\n'
        '    "stop": 160.0\n'
        '  }\n'
        '}'
    )
