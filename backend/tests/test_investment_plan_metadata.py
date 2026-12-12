"""Both runners must save the same investment_plan metadata.

The web runner (analysis_service) and the standalone runner each built this by hand and
drifted: standalone reports never got recommendation_missing_reason, which SKILL.md
promises when the Research Manager's structured call fails and the call is null.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import analysis_service

from tests.test_analysis_capacity import COMPLETE_REPORTS, runtime  # noqa: F401 (fixture)
from tests.test_standalone_event_baseline import _MARKET_CHUNK, _run_standalone

# Differ per run by design (run date, clock, configured models), not by runner logic.
_PER_RUN_KEYS = {"analysis_date", "generated_at", "models_used"}

_NORMAL_PLAN = {
    "investment_plan": "Plan",
    "recommendation": "SELL",
    "recommendation_score": 2,
    "expected_return_pct": -8.0,
    "bull_summary": ["bull point"],
    "bear_summary": ["bear point"],
    "neutral_summary": ["neutral point"],
    "investment_plan_key_takeaways": ["Trim exposure"],
    "report_usage": {"investment_plan": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "cost_usd": 0.01}},
}

_FALLBACK_PLAN = {"investment_plan": "Plain-text plan", "recommendation": None, "recommendation_score": None}


def _web_meta(rt, monkeypatch, plan_chunk):
    saved = {}
    real_save = analysis_service.save_report

    def capture(run_id, key, content=None, metadata=None, **kw):
        saved[key] = metadata
        return real_save(run_id, key, content=content, metadata=metadata, **kw)

    monkeypatch.setattr(analysis_service, "save_report", capture)
    # Same quote the standalone helper fakes, so price/currency can be compared.
    rt.gateway.get_quote = lambda _ticker: {"current_price": 101.5, "currency": "usd"}
    rt.streams["PLAN"] = lambda: iter([dict(plan_chunk), dict(COMPLETE_REPORTS)])
    rt.start("PLAN")
    rt.executor.shutdown(wait=True)
    return saved["investment_plan"]


def _standalone_meta(monkeypatch, tmp_path, plan_chunk):
    chunks = [_MARKET_CHUNK, dict(plan_chunk), {"trader_investment_plan": "Trader plan"}]
    saved, _, _ = _run_standalone(monkeypatch, tmp_path, event_summary=RuntimeError("n/a"), chunks=chunks)
    return saved["investment_plan"][2]


def _comparable(meta):
    return {k: v for k, v in meta.items() if k not in _PER_RUN_KEYS}


def test_no_recommendation_saves_missing_reason_from_both_runners(runtime, monkeypatch, tmp_path):  # noqa: F811
    web = _web_meta(runtime, monkeypatch, _FALLBACK_PLAN)
    standalone = _standalone_meta(monkeypatch, tmp_path, _FALLBACK_PLAN)

    for meta in (web, standalone):
        assert meta.get("recommendation") is None
        assert meta["recommendation_missing_reason"] == "structured_output_failed"
        assert meta.get("confidence") is None
        assert "metadata" not in meta
    assert _comparable(web) == _comparable(standalone)


def test_normal_plan_saves_same_flat_metadata_from_both_runners(runtime, monkeypatch, tmp_path):  # noqa: F811
    web = _web_meta(runtime, monkeypatch, _NORMAL_PLAN)
    standalone = _standalone_meta(monkeypatch, tmp_path, _NORMAL_PLAN)

    assert _comparable(web) == _comparable(standalone)
    meta = standalone
    assert "metadata" not in meta
    assert "recommendation_missing_reason" not in meta
    assert meta["recommendation"] == "SELL"
    assert meta["score"] == 2
    assert meta["confidence"] == 0.4
    assert meta["score_label"] == "Conviction Score"
    assert meta["expected_return_pct"] == -8.0
    assert meta["current_price"] == 101.5
    assert meta["currency"] == "USD"
    assert meta["total_tokens"] == 15
    assert meta["key_takeaways"] == ["Trim exposure"]
    assert meta["bull_viewpoint"] == ["bull point"]
    assert meta["bear_viewpoint"] == ["bear point"]
    assert meta["neutral_viewpoint"] == ["neutral point"]
    assert meta["resources"] == [] and meta["agent_steps"] == []
