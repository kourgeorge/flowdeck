"""Both runners must save the same trader_investment_plan metadata.

The standalone runner's hand-written trader save never passed tps_plan, so hand-run
reports lost the entry/stop/target plan that report_service and the chat agent read,
while the web runner (analysis_service) saved it.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import analysis_service

from tests.test_analysis_capacity import COMPLETE_REPORTS, runtime  # noqa: F401 (fixture)
from tests.test_standalone_event_baseline import _MARKET_CHUNK, _run_standalone

# Differ per run by design (run date, clock, configured models), not by runner logic.
_PER_RUN_KEYS = {"analysis_date", "generated_at", "models_used"}

_TPS = '{"entry": {"price": 100.0}, "stop": {"price": 92.0}, "targets": [{"price": 118.0}]}'

_USAGE = {"input_tokens": 20, "output_tokens": 8, "total_tokens": 28, "cost_usd": 0.02, "per_call": []}

_STEP_BASE = {
    "agent": "Trader",
    "phase": "trade_execution",
    "kind": "report_synthesis",
    "report_key": "trader_investment_plan",
    "status": "completed",
}

_PLAN_CHUNK = {
    "trader_investment_plan": "Buy near 100, stop 92, target 118.",
    "trader_recommendation": "BUY",
    "trader_tps_plan": _TPS,
    "trader_key_takeaways": ["Buy near 100"],
    "report_usage": {"trader_investment_plan": _USAGE},
    "report_resources_by_report": {"trader_investment_plan": [{"title": "10-Q", "url": "https://example.com/q"}]},
    "report_steps_by_report": {"trader_investment_plan": [dict(_STEP_BASE, extra={"tps_plan": _TPS, "tps_withheld_reason": None})]},
}

# What the Trader emits when it withholds the plan (T-265): empty trader_tps_plan, the
# reason appended to the text and takeaways and recorded on the agent step.
_REASON = "no live price"
_WITHHELD_CHUNK = {
    "trader_investment_plan": f"Buy on weakness.\n\nTrade plan withheld: {_REASON}",
    "trader_recommendation": "BUY",
    "trader_tps_plan": "",
    "trader_key_takeaways": [f"Trade plan withheld: {_REASON}", "Buy on weakness"],
    "report_usage": {"trader_investment_plan": _USAGE},
    "report_steps_by_report": {"trader_investment_plan": [dict(_STEP_BASE, extra={"tps_plan": None, "tps_withheld_reason": _REASON})]},
}


def _web_save(rt, monkeypatch, trader_chunk):
    saved = {}
    real_save = analysis_service.save_report

    def capture(run_id, key, content=None, metadata=None, **kw):
        saved[key] = (content, metadata)
        return real_save(run_id, key, content=content, metadata=metadata, **kw)

    monkeypatch.setattr(analysis_service, "save_report", capture)
    others = {k: v for k, v in COMPLETE_REPORTS.items() if k != "trader_investment_plan"}
    rt.streams["TRDR"] = lambda: iter([others, dict(trader_chunk)])
    rt.start("TRDR")
    rt.executor.shutdown(wait=True)
    return saved["trader_investment_plan"]


def _standalone_save(monkeypatch, tmp_path, trader_chunk):
    # Same event signal the runtime fixture fakes for the web runner.
    summary = SimpleNamespace(event_score=0, dominant_events=[])
    saved, _, _ = _run_standalone(
        monkeypatch, tmp_path, event_summary=summary, chunks=[_MARKET_CHUNK, dict(trader_chunk)],
    )
    _, content, meta = saved["trader_investment_plan"]
    return content, meta


def _comparable(meta):
    return {k: v for k, v in meta.items() if k not in _PER_RUN_KEYS}


def test_tps_plan_saved_by_both_runners(runtime, monkeypatch, tmp_path):  # noqa: F811
    web_content, web = _web_save(runtime, monkeypatch, _PLAN_CHUNK)
    sa_content, standalone = _standalone_save(monkeypatch, tmp_path, _PLAN_CHUNK)

    assert web["tps_plan"] == _TPS
    assert standalone["tps_plan"] == _TPS
    assert web_content == sa_content
    assert _comparable(web) == _comparable(standalone)
    assert standalone["recommendation"] == "BUY"
    assert standalone["total_tokens"] == 28
    assert standalone["resources"] == [{"title": "10-Q", "url": "https://example.com/q"}]
    assert standalone["event_score"] == 0
    assert standalone["dominant_events"] == []
    assert standalone["key_takeaways"] == ["Buy near 100"]


def test_withheld_plan_saved_the_same_by_both_runners(runtime, monkeypatch, tmp_path):  # noqa: F811
    web_content, web = _web_save(runtime, monkeypatch, _WITHHELD_CHUNK)
    sa_content, standalone = _standalone_save(monkeypatch, tmp_path, _WITHHELD_CHUNK)

    for content, meta in ((web_content, web), (sa_content, standalone)):
        # Honest emptiness: no tps_plan key at all, never an empty string.
        assert meta.get("tps_plan") is None
        assert content.endswith(f"Trade plan withheld: {_REASON}")
        assert meta["key_takeaways"][0] == f"Trade plan withheld: {_REASON}"
        assert meta["agent_steps"][0]["extra"]["tps_withheld_reason"] == _REASON
    assert web_content == sa_content
    assert _comparable(web) == _comparable(standalone)
