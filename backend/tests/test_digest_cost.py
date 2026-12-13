"""A brief's cost is priced by ai_engine.llm_usage, so an unpriced model is unknown, not $0.

langchain_community's get_openai_callback priced gpt-6.1-sol briefs as a known $0.00
because its own price table has no gpt-6.x entry.
"""
from __future__ import annotations

from typing import Any, List

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from ai_engine.briefing_agent import runner
from ai_engine.briefing_agent.state import DigestContext, MarketInterpretation
from services import cost_facts
from services.digest_service import build_digest_metadata


class _FakeChat(BaseChatModel):
    """Answers each call with the next (input, output) token count, reporting `model`."""

    model: str
    usages: List[tuple]
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake-usage-chat"

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        inp, out = self.usages[self.calls]
        self.calls += 1
        message = AIMessage(
            content="ok",
            usage_metadata={"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out},
            response_metadata={"model_name": self.model},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


def _run_brief(monkeypatch, quick: _FakeChat, deep: _FakeChat, market_uses_llm: bool = True):
    llms = {"quick": quick, "deep": deep}
    monkeypatch.setattr(runner, "get_config_from_env", lambda: {})
    monkeypatch.setattr(runner, "get_llm", lambda kind, cfg, *a, **k: llms[kind])
    monkeypatch.setattr(
        runner, "build_digest_context",
        lambda **k: DigestContext(tickers=[], priority_tickers=[], global_news={"items": ["Fed"]}),
    )
    monkeypatch.setattr(runner, "run_focus_selector", lambda state, llm: None)
    monkeypatch.setattr(runner, "run_ticker_interpreter", lambda state, llm: {})
    monkeypatch.setattr(runner, "run_recent_briefs_summarizer", lambda state, llm: "")

    def market(state, llm):
        if market_uses_llm:
            llm.invoke("market")
        return MarketInterpretation(summary="Mixed.", relevance_to_portfolio="Broad.")

    def narrative(state, llm):
        llm.invoke("write")
        return "Brief", "Watch rates."

    monkeypatch.setattr(runner, "run_market_interpreter", market)
    monkeypatch.setattr(runner, "run_narrative_writer", narrative)
    return runner.run_digest(user_id=7, digest_date="2026-12-10", db=object())


def test_gpt_6_1_sol_brief_is_priced(monkeypatch):
    # 100k in / 20k out at $2 / $10 per 1M = 0.2 + 0.2.
    quick = _FakeChat(model="gpt-6.1-sol", usages=[(60_000, 10_000)])
    deep = _FakeChat(model="chatgpt/gpt-6.1-sol", usages=[(40_000, 10_000)])
    result = _run_brief(monkeypatch, quick, deep)

    assert result.cost_usd == pytest.approx(0.4)
    assert result.input_tokens == 100_000
    assert result.output_tokens == 20_000
    assert result.total_tokens == 120_000
    assert result.known_cost_usd is None
    assert result.unknown_cost_calls is None
    assert [c["model"] for c in result.per_call] == ["gpt-6.1-sol", "chatgpt/gpt-6.1-sol"]


def test_unknown_model_brief_cost_is_unknown(monkeypatch):
    quick = _FakeChat(model="mystery-model", usages=[])
    deep = _FakeChat(model="mystery-model", usages=[(30_000, 5_000)])
    result = _run_brief(monkeypatch, quick, deep, market_uses_llm=False)

    assert result.cost_usd is None
    assert result.unknown_cost_calls == 1
    assert result.known_cost_usd == 0.0
    assert result.input_tokens == 30_000
    assert result.output_tokens == 5_000
    assert result.total_tokens == 35_000


def test_mixed_brief_keeps_priced_part(monkeypatch):
    quick = _FakeChat(model="gpt-6.1-sol", usages=[(100_000, 20_000)])
    deep = _FakeChat(model="mystery-model", usages=[(10_000, 1_000)])
    result = _run_brief(monkeypatch, quick, deep)

    assert result.cost_usd is None
    assert result.known_cost_usd == pytest.approx(0.4)
    assert result.unknown_cost_calls == 1
    assert result.total_tokens == 131_000


def test_digest_metadata_keeps_unknown_cost(monkeypatch):
    unknown = _run_brief(
        monkeypatch,
        _FakeChat(model="mystery-model", usages=[(30_000, 5_000)]),
        _FakeChat(model="mystery-model", usages=[(10_000, 1_000)]),
    )
    meta = build_digest_metadata(unknown, digest_date="2026-12-10", span_type="daily")

    # The None must be stored: a missing key reads as a legacy, known $0.
    assert "cost_usd" in meta and meta["cost_usd"] is None
    assert meta["unknown_cost_calls"] == 2
    assert meta["known_cost_usd"] == 0.0
    assert len(meta["per_call"]) == 2
    assert meta["total_tokens"] == 46_000
    assert cost_facts.cost_unknown(meta) is True
    assert cost_facts.display_cost(meta) is None
    parts = cost_facts.model_usage(meta)
    assert {p["model"] for p in parts} == {"mystery-model"}
    assert all(p.get("cost_unknown") for p in parts)


def test_digest_metadata_mixed_and_priced(monkeypatch):
    mixed = _run_brief(
        monkeypatch,
        _FakeChat(model="gpt-6.1-sol", usages=[(100_000, 20_000)]),
        _FakeChat(model="mystery-model", usages=[(10_000, 1_000)]),
    )
    meta = build_digest_metadata(mixed, digest_date="2026-12-10", span_type="daily")
    assert meta["cost_usd"] is None
    assert meta["known_cost_usd"] == pytest.approx(0.4)
    assert cost_facts.cost_unknown(meta) is True
    assert cost_facts.known_cost(meta) == pytest.approx(0.4)
    by_model = {p["model"]: p for p in cost_facts.model_usage(meta)}
    assert by_model["gpt-6.1-sol"]["cost_usd"] == pytest.approx(0.4)
    assert by_model["mystery-model"]["cost_unknown"] is True

    priced = _run_brief(
        monkeypatch,
        _FakeChat(model="gpt-6.1-sol", usages=[(60_000, 10_000)]),
        _FakeChat(model="gpt-6.1-sol", usages=[(40_000, 10_000)]),
    )
    meta = build_digest_metadata(priced, digest_date="2026-12-10", span_type="daily")
    assert meta["cost_usd"] == pytest.approx(0.4)
    assert "known_cost_usd" not in meta and "unknown_cost_calls" not in meta
    assert cost_facts.cost_unknown(meta) is False
    assert cost_facts.display_cost(meta) == pytest.approx(0.4)
