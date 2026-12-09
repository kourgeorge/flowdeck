"""The watchlist evidence extractor must not lose a ticker when the LLM gives no
structured answer.

structured_output() forces a function call, but GPT-6 on LiteLLM sometimes
replies in plain text, so the parser returns None. Stage 2 used to turn that into
an empty EvidencePacket, and stage 7 then left the ticker out of BUY ranking and
the sell list even though the payload had the recommendation.
"""

import sys
from pathlib import Path

_WC = Path(__file__).resolve().parents[2] / "ai_engine" / "watchlist_consulting"
if str(_WC) not in sys.path:
    sys.path.insert(0, str(_WC))

import ai_engine.llm_provider as llm_provider  # noqa: E402
import stage2_evidence_extractor as stage2  # noqa: E402
from pipeline_schemas import EvidencePacket, ThemeOutput, UserIntent  # noqa: E402
from stage7_action_engine import run_action_engine  # noqa: E402


class _FakeChain:
    def __init__(self, result):
        self._result = result

    def invoke(self, _messages):
        return self._result


def _patch_llm(monkeypatch, result):
    monkeypatch.setattr(llm_provider, "structured_output", lambda llm, schema: _FakeChain(result))
    monkeypatch.setattr(stage2, "_get_llm", lambda: object())


def _entry(rec):
    return {
        "ticker": "AAPL",
        "recommendation": rec,
        "key_takeaways": ["Services growth"],
        "bear_viewpoint": ["China risk"],
        "expected_return_pct": 12,
    }


def test_llm_returning_none_falls_back_to_heuristic(monkeypatch):
    _patch_llm(monkeypatch, None)
    [packet] = stage2.run_evidence_extractor([_entry("BUY")])
    assert packet.ticker == "AAPL"
    assert packet.thesis_bullets == ["Services growth"]
    assert packet.key_risks == ["China risk"]
    assert packet.action_candidate.action == "buy"
    assert packet.scenario_range.base_return_pct == 12


def test_sell_ticker_reaches_action_engine_when_llm_returns_none(monkeypatch):
    _patch_llm(monkeypatch, None)
    packets = stage2.run_evidence_extractor([_entry("SELL")])
    intent = UserIntent(investor_style="long-term", risk_budget="med", time_horizon="years", report_style="concise")
    actions = run_action_engine(intent, packets, ThemeOutput())
    avoid = [a for a in actions.actions_ranked if a.category == "avoid"]
    assert avoid and "AAPL" in avoid[0].tickers


def test_empty_llm_packet_falls_back_to_heuristic(monkeypatch):
    _patch_llm(monkeypatch, EvidencePacket(ticker="AAPL"))
    [packet] = stage2.run_evidence_extractor([_entry("BUY")])
    assert packet.thesis_bullets == ["Services growth"]
    assert packet.key_risks == ["China risk"]
    assert packet.action_candidate.action == "buy"


def test_fallback_keeps_no_action_without_platform_recommendation(monkeypatch):
    _patch_llm(monkeypatch, None)
    [packet] = stage2.run_evidence_extractor([_entry(None)])
    assert packet.action_candidate is None
