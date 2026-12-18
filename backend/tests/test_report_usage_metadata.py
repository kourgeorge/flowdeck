"""Report metadata must carry per_call so cost_facts can split cost by model.

The usage-to-metadata copy was written four times; the standalone runner's
_write_report copy skipped per_call, so standalone runs lost the per-model split.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from services.analysis_report_helpers import apply_llm_usage
from test_standalone_event_baseline import _run_standalone

_PER_CALL = [{"model": "gpt-x", "input_tokens": 7, "output_tokens": 3, "cost_usd": 0.002}]
_USAGE = {
    "input_tokens": 7,
    "output_tokens": 3,
    "total_tokens": 10,
    "cost_usd": 0.002,
    "per_call": _PER_CALL,
}


def test_apply_llm_usage_keeps_per_call():
    meta = {"score": 3}
    apply_llm_usage(meta, _USAGE)
    assert meta == {"score": 3, **_USAGE}


def test_apply_llm_usage_none_leaves_meta_unchanged():
    meta = {"score": 3}
    apply_llm_usage(meta, None)
    assert meta == {"score": 3}


def test_apply_llm_usage_defaults_per_call_to_empty_list():
    meta = {}
    apply_llm_usage(meta, {"total_tokens": 4})
    assert meta["per_call"] == []


def test_standalone_write_report_stores_per_call(monkeypatch, tmp_path):
    chunks = [
        {
            "trader_investment_plan": "Trader plan",
            "trader_recommendation": "BUY",
            "report_usage": {"trader_investment_plan": _USAGE},
        },
    ]
    saved, _, _ = _run_standalone(monkeypatch, tmp_path, event_summary=RuntimeError("n/a"), chunks=chunks)

    meta = saved["trader_investment_plan"][2]
    assert meta["per_call"] == _PER_CALL
    assert meta["total_tokens"] == 10
    assert meta["cost_usd"] == 0.002


def test_build_saved_report_sets_usage_resources_and_steps():
    from services.analysis_report_helpers import build_saved_report

    steps = [{"agent": "Trader", "step": 1}]
    resources = [{"title": "10-K"}]
    content, meta = build_saved_report(
        "Plan text",
        4,
        "Conviction",
        ["one", "", "two"],
        llm_usage=_USAGE,
        resources=resources,
        agent_steps=steps,
        analysis_date="2026-03-01",
        generated_at="2026-03-01T10:00:00",
        models_used={"deep_think": "m"},
        event_score=2.5,
        skipped=None,
    )

    assert content == "Plan text"
    assert meta == {
        "score_label": "Conviction",
        "analysis_date": "2026-03-01",
        "generated_at": "2026-03-01T10:00:00",
        "models_used": {"deep_think": "m"},
        "score": 4,
        "key_takeaways": ["one", "two"],
        "event_score": 2.5,
        **_USAGE,
        "resources": resources,
        "agent_steps": steps,
    }


def test_build_saved_report_leaves_out_resources_when_none():
    from services.analysis_report_helpers import build_saved_report

    content, meta = build_saved_report(
        None, None, None, [],
        agent_steps=[],
        analysis_date="d", generated_at="g", models_used={},
    )
    assert content == ""
    assert "resources" not in meta and "per_call" not in meta
    assert meta["agent_steps"] == [] and meta["score_label"] == "Score"
