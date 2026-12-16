import json

from ai_engine.tradingagents.agents.trader.trader import tps_levels
from routers.tickers import _report_data


def _plan(**overrides):
    plan = {
        "instrument": "ACME",
        "timeframe": "1D",
        "side": "long",
        "entry": {"near": "324.97 ±1%"},
        "risk": {"max_loss": "1%", "stop": 320.0},
        "take_profit": {"tp1": "351.21 sell 50%"},
    }
    plan.update(overrides)
    return json.dumps(plan)


def test_reads_entry_stop_and_first_target():
    assert tps_levels(_plan()) == {"side": "long", "entry": 324.97, "stop": 320.0, "tp1": 351.21}


def test_entry_without_a_number_is_none():
    assert tps_levels(_plan(entry={"near": "current price ±1%"}))["entry"] is None


def test_zero_and_nan_stop_are_none():
    assert tps_levels(_plan(risk={"max_loss": "1%", "stop": 0.0}))["stop"] is None
    # json.dumps writes NaN, which is how a NaN stop would be stored.
    assert tps_levels(_plan(risk={"max_loss": "1%", "stop": float("nan")}))["stop"] is None


def test_missing_take_profit_gives_no_target():
    plan = json.loads(_plan())
    plan.pop("take_profit")
    assert tps_levels(json.dumps(plan))["tp1"] is None


def test_short_keeps_its_side():
    levels = tps_levels(_plan(side="short", entry={"near": 300}, risk={"max_loss": "1%", "stop": 310}))
    assert levels["side"] == "short"
    assert levels["entry"] == 300.0 and levels["stop"] == 310.0


def test_no_plan_gives_none():
    assert tps_levels(None) is None
    assert tps_levels("") is None
    assert tps_levels("not json") is None


def test_report_data_carries_levels_next_to_plan():
    data = _report_data({"content": "x", "tps_plan": _plan()}, include_cost=False)
    assert data.tps_levels == {"side": "long", "entry": 324.97, "stop": 320.0, "tp1": 351.21}
    withheld = _report_data({"content": "x", "tps_plan": None}, include_cost=False)
    assert withheld.tps_levels is None
