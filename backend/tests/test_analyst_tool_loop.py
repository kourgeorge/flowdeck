"""
Tool-call handling and usage totals in run_self_contained_analyst.

The tool-running block runs in two places: the main ReAct loop and the one extra
cycle after the "you never called the calculator" nudge. Both must treat a
calculator call the same way (a success sets the snapshot the structured output is
checked against, a failure clears it and feeds the error back to the model), and
every LLM call's usage must end up in the report's totals.
"""

from typing import Any, Dict, List, Optional

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, Field

from ai_engine.tradingagents.agents.analysts import self_contained_analyst as sca


class _Output(BaseModel):
    report: str = Field(description="report")
    valuation_score: int = Field(ge=1, le=5, description="score")
    fair_value_bear: Optional[float] = None
    fair_value_bull: Optional[float] = None


class _FakeLLM:
    """Pops one canned AIMessage per think step; callable for the narrative fallback.

    Every message the chain is given is recorded, so tests can see the exact
    ToolMessages that were fed back to the model.
    """

    def __init__(self, think: List[AIMessage], narrative: Optional[List[AIMessage]] = None):
        self._think = list(think)
        self._narrative = list(narrative or [])
        self.seen_inputs: List[Any] = []

    def bind_tools(self, tools):
        # Pop per invoke, not per bind, so the fake works whether the analyst binds
        # the tools once or before every think step.
        def _respond(prompt_value, **kwargs):
            self.seen_inputs.append(list(prompt_value.to_messages()))
            return self._think.pop(0)

        return RunnableLambda(_respond)

    def __call__(self, prompt_value):
        self.seen_inputs.append(list(prompt_value.to_messages()))
        return self._narrative.pop(0)


def _build_prompt(**kwargs):
    from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

    return ChatPromptTemplate.from_messages([
        ("system", "Test analyst for {ticker}."),
        MessagesPlaceholder(variable_name="messages"),
    ]).partial(ticker=kwargs["ticker"])


def _usage(n: int) -> Dict[str, Any]:
    return {
        "input_tokens": n,
        "output_tokens": 2 * n,
        "total_tokens": 3 * n,
        "cost_usd": n / 1000,
        "per_call": [{"model": f"m{n}", "input_tokens": n}],
    }


def _msg(usage_n: int, tool_calls=None, content: str = "") -> AIMessage:
    # The fake usage is carried on the message so the patched _capture_usage can
    # return a distinct, known amount per LLM call.
    return AIMessage(content=content, tool_calls=tool_calls or [], response_metadata={"n": usage_n})


def _calc_call(call_id: str = "call_1") -> List[Dict[str, Any]]:
    return [{
        "name": "calculate_multi_method_valuation",
        "args": {"ticker": "TEST"},
        "id": call_id,
        "type": "tool_call",
    }]


_GOOD_PAYLOAD = '{"valuation_available": true, "fair_value_bear": null, "fair_value_bull": 180.0}'


def _good_tool():
    def calculate_multi_method_valuation(ticker: str) -> str:
        return _GOOD_PAYLOAD
    return calculate_multi_method_valuation


def _failing_tool():
    def calculate_multi_method_valuation(ticker: str) -> str:
        raise RuntimeError("boom")
    return calculate_multi_method_valuation


@pytest.fixture
def patched(monkeypatch):
    def fake_capture(message, llm):
        n = (getattr(message, "response_metadata", None) or {}).get("n")
        return _usage(n) if n else None

    final = {"usage": _usage(100), "result": _Output(
        report="Real report.", valuation_score=3, fair_value_bear=90.0, fair_value_bull=180.0,
    )}

    def fake_structured(chain, messages, **kwargs):
        final["messages"] = list(messages["messages"])
        res = final["result"]
        if res is None:
            return None, None, None, [], None
        return res.report, res.valuation_score, final["usage"], ["t"], res

    monkeypatch.setattr(sca, "_capture_usage", fake_capture)
    monkeypatch.setattr(sca, "structured_output", lambda llm, cls: RunnableLambda(lambda x: x))
    monkeypatch.setattr(sca, "try_structured_response", fake_structured)
    return final


def _run(llm, tool, max_iterations=2):
    return sca.run_self_contained_analyst(
        state={"trade_date": "2026-12-10", "company_of_interest": "TEST"},
        llm=llm,
        tools=[tool],
        prompt_builder=_build_prompt,
        structured_output_class=_Output,
        score_field="valuation_score",
        report_field="valuation_report",
        agent_name="Valuation Analyst",
        max_iterations=max_iterations,
    )


def _tool_steps(result):
    return [
        s for s in result["report_steps_by_report"]["valuation_report"]
        if s.get("kind") == "tool_result"
    ]


def _comparable(step: Dict[str, Any]) -> Dict[str, Any]:
    # Only the iteration number (and the capture time) should differ between the paths.
    return {k: v for k, v in step.items() if k not in ("iteration", "captured_at")}


def _tool_messages(final: Dict[str, Any]) -> List[ToolMessage]:
    """ToolMessages in the history handed to the final structured-output call."""
    return [m for m in final["messages"] if isinstance(m, ToolMessage)]


def _main_loop_llm():
    return _FakeLLM([_msg(1, _calc_call()), _msg(2)])


def _nudge_llm():
    return _FakeLLM([_msg(1), _msg(2, _calc_call())])


@pytest.mark.parametrize("make_llm,iteration", [(_main_loop_llm, 1), (_nudge_llm, 3)])
def test_successful_calculator_call_sets_snapshot(patched, make_llm, iteration):
    llm = make_llm()
    result = _run(llm, _good_tool())

    # The snapshot was set: the tool's null bear overrides the model's 90.0, while
    # the bull value the tool did compute is kept.
    assert result["fair_value_bear"] is None
    assert result["fair_value_bull"] == 180.0
    assert result["valuation_report"] == "Real report."
    assert result["valuation_score"] == 3

    steps = _tool_steps(result)
    assert len(steps) == 1
    assert steps[0]["status"] == "completed"
    assert steps[0]["iteration"] == iteration
    assert steps[0]["summary"] == "calculate_multi_method_valuation returned successfully"
    assert result["report_resources"], "tool result should be recorded as a resource"


def test_failing_calculator_in_main_loop_clears_snapshot_and_reports_error(patched):
    # First call succeeds (snapshot set), the retry raises: the latest call wins.
    llm = _FakeLLM([_msg(1, _calc_call("a")), _msg(2, _calc_call("b")), _msg(3)])
    tools_seq = iter([_GOOD_PAYLOAD, RuntimeError("boom")])

    def calculate_multi_method_valuation(ticker: str) -> str:
        item = next(tools_seq)
        if isinstance(item, Exception):
            raise item
        return item

    result = _run(llm, calculate_multi_method_valuation, max_iterations=3)

    assert "unavailable" in result["valuation_report"].lower()
    assert "calculate_multi_method_valuation tool failed: boom" in result["valuation_report"]
    assert result["valuation_score"] is None
    # Snapshot cleared: the enforcement step does not see the earlier null bear, and
    # the unavailable gate blanks both instead.
    assert result["fair_value_bull"] is None

    tool_msgs = _tool_messages(patched)
    assert [m.content for m in tool_msgs] == [_GOOD_PAYLOAD, "Error: boom"]
    assert [m.tool_call_id for m in tool_msgs] == ["a", "b"]


def test_tool_call_block_is_identical_in_main_loop_and_nudge(patched):
    for tool_factory in (_good_tool, _failing_tool):
        main_llm, nudge_llm = _main_loop_llm(), _nudge_llm()
        main = _run(main_llm, tool_factory())
        main_msgs = _tool_messages(patched)
        nudge = _run(nudge_llm, tool_factory())
        nudge_msgs = _tool_messages(patched)
        assert [(m.content, m.tool_call_id, m.name) for m in main_msgs] == [
            (m.content, m.tool_call_id, m.name) for m in nudge_msgs
        ]
        assert len(main_msgs) == 1

        main_steps, nudge_steps = _tool_steps(main), _tool_steps(nudge)
        assert [_comparable(s) for s in main_steps] == [_comparable(s) for s in nudge_steps]
        assert main_steps[0]["iteration"] == 1
        assert nudge_steps[0]["iteration"] == 3

        if tool_factory is _failing_tool:
            assert main_msgs[0].content == "Error: boom"
            assert main_steps[0]["status"] == "error"
            assert main_steps[0]["summary"] == "calculate_multi_method_valuation failed"
            assert "calculate_multi_method_valuation tool failed: boom" in main["valuation_report"]
            assert main["valuation_report"] == nudge["valuation_report"]
            assert main["report_resources"] == [] and nudge["report_resources"] == []


def _assert_every_tool_call_answered(messages):
    """Convert with langchain_openai's own converter, the exact payload the API sees.

    The OpenAI/Azure API rejects a request with a 400 when an assistant tool_call id
    has no tool message replying to it before the next assistant turn.
    """
    from langchain_openai.chat_models.base import _convert_message_to_dict

    payload = [_convert_message_to_dict(m) for m in messages]
    pending: set = set()
    asked = 0
    for entry in payload:
        if entry["role"] == "assistant":
            assert not pending, f"tool calls left unanswered: {pending}"
            ids = {tc["id"] for tc in entry.get("tool_calls") or []}
            asked += len(ids)
            pending = ids
        elif entry["role"] == "tool":
            pending.discard(entry["tool_call_id"])
    assert not pending, f"tool calls left unanswered: {pending}"
    assert asked, "the scenario should have sent at least one tool call"
    return payload


def test_unknown_tool_name_gets_an_error_reply(patched):
    calls = _calc_call("known") + [
        {"name": "multi_tool_use.parallel", "args": {}, "id": "made_up", "type": "tool_call"},
    ]
    llm = _FakeLLM([_msg(1, calls), _msg(2, content="done")])
    result = _run(llm, _good_tool(), max_iterations=2)

    payload = _assert_every_tool_call_answered(patched["messages"])
    replies = {e["tool_call_id"]: e["content"] for e in payload if e["role"] == "tool"}
    assert replies["known"] == _GOOD_PAYLOAD
    assert replies["made_up"] == (
        "Unknown tool 'multi_tool_use.parallel'. "
        "Available tools: calculate_multi_method_valuation."
    )
    # The analyst finished normally with the real calculator result.
    assert result["valuation_report"] == "Real report."
    assert result["valuation_score"] == 3
    # The next think call also saw both replies (it would have 400'd otherwise).
    assert sum(isinstance(m, ToolMessage) for m in llm.seen_inputs[1]) == 2


def test_invalid_tool_call_gets_a_retry_reply_and_loop_continues(patched):
    invalid = AIMessage(
        content="",
        invalid_tool_calls=[{
            "name": "other_tool",
            "args": '{"ticker": "TE',
            "id": "broken",
            "error": "Unterminated string",
            "type": "invalid_tool_call",
        }],
        response_metadata={"n": 1},
    )
    good_call = [{"name": "other_tool", "args": {"ticker": "TEST"}, "id": "ok", "type": "tool_call"}]
    llm = _FakeLLM([invalid, _msg(2, good_call), _msg(3, content="done")])

    def other_tool(ticker: str) -> str:
        return "fine"

    result = _run(llm, other_tool, max_iterations=3)

    payload = _assert_every_tool_call_answered(patched["messages"])
    replies = {e["tool_call_id"]: e["content"] for e in payload if e["role"] == "tool"}
    assert "could not be read" in replies["broken"]
    assert "valid JSON" in replies["broken"]
    assert replies["ok"] == "fine"
    # The loop kept going after the invalid-only turn: all three think calls ran.
    assert len(llm.seen_inputs) == 3
    assert result["valuation_report"] == "Real report."


def test_invalid_tool_call_in_nudge_gets_a_reply(patched):
    # The main loop stops without tools, so the nudge runs; the model answers it with
    # only an unreadable call. That call must still get a reply, or the next API call
    # (the structured output) 400s on the nudge path alone.
    invalid = AIMessage(
        content="",
        invalid_tool_calls=[{
            "name": "calculate_multi_method_valuation",
            "args": '{"ticker": "TE',
            "id": "broken_nudge",
            "error": "Unterminated string",
            "type": "invalid_tool_call",
        }],
        response_metadata={"n": 2},
    )
    llm = _FakeLLM([_msg(1), invalid])
    result = _run(llm, _good_tool(), max_iterations=2)

    payload = _assert_every_tool_call_answered(patched["messages"])
    replies = {e["tool_call_id"]: e["content"] for e in payload if e["role"] == "tool"}
    assert "could not be read" in replies["broken_nudge"]
    assert "valid JSON" in replies["broken_nudge"]

    decisions = [
        s for s in result["report_steps_by_report"]["valuation_report"]
        if s.get("kind") == "llm_decision"
    ]
    assert [(s["iteration"], s["status"], s["summary"]) for s in decisions] == [
        (1, "final_answer_ready", "Valuation Analyst completed tool gathering"),
        (3, "tool_calls_requested", "Valuation Analyst requested 1 tool call(s) after nudge"),
    ]
    # The calculator never ran, so the report is refused rather than guessed.
    assert result["valuation_score"] is None
    assert "unavailable" in result["valuation_report"].lower()


def test_ignored_nudge_records_its_decision_step(patched):
    llm = _FakeLLM([_msg(1), _msg(2, content="no")])
    result = _run(llm, _good_tool(), max_iterations=2)
    decisions = [
        s for s in result["report_steps_by_report"]["valuation_report"]
        if s.get("kind") == "llm_decision"
    ]
    assert [(s["iteration"], s["status"], s["summary"]) for s in decisions] == [
        (1, "final_answer_ready", "Valuation Analyst completed tool gathering"),
        (3, "final_answer_ready", "Valuation Analyst ignored the calculator nudge"),
    ]
    assert len(llm.seen_inputs) == 2


def _expected_total(ns):
    return {
        "input_tokens": sum(ns),
        "output_tokens": sum(2 * n for n in ns),
        "total_tokens": sum(3 * n for n in ns),
        "cost_usd": pytest.approx(sum(n / 1000 for n in ns)),
        "per_call": [{"model": f"m{n}", "input_tokens": n} for n in ns],
    }


def test_usage_totals_sum_main_loop_nudge_and_final(patched):
    # Main loop calls a non-calculator tool so the nudge still runs.
    other_call = [{"name": "other_tool", "args": {"ticker": "T"}, "id": "a", "type": "tool_call"}]
    llm = _FakeLLM([_msg(1, other_call), _msg(2), _msg(4, _calc_call("b"))])

    def other_tool(ticker: str) -> str:
        return "ok"

    def calculate_multi_method_valuation(ticker: str) -> str:
        return _GOOD_PAYLOAD

    result = sca.run_self_contained_analyst(
        state={"trade_date": "2026-12-10", "company_of_interest": "TEST"},
        llm=llm,
        tools=[other_tool, calculate_multi_method_valuation],
        prompt_builder=_build_prompt,
        structured_output_class=_Output,
        score_field="valuation_score",
        report_field="valuation_report",
        agent_name="Valuation Analyst",
        max_iterations=2,
    )
    total = result["report_usage"]["valuation_report"]
    assert total == _expected_total([1, 2, 4, 100])


def test_usage_totals_include_narrative_fallback_attempts(patched):
    patched["result"] = None  # structured output fails -> narrative fallback
    llm = _FakeLLM(
        think=[_msg(1, _calc_call()), _msg(2)],
        narrative=[_msg(8, content=""), _msg(16, content="Narrative report.")],
    )
    result = _run(llm, _good_tool())

    assert result["valuation_report"] == "Narrative report."
    assert isinstance(llm.seen_inputs[-1][-1], HumanMessage)
    total = result["report_usage"]["valuation_report"]
    assert total == _expected_total([1, 2, 8, 16])
    fallback_step = result["report_steps_by_report"]["valuation_report"][-1]
    # The step records the last attempt's usage (make_agent_step drops per_call).
    assert fallback_step["usage"]["input_tokens"] == 16


def test_calls_without_usage_add_nothing(patched):
    patched["usage"] = None
    llm = _FakeLLM([_msg(0, _calc_call()), _msg(5)])
    result = _run(llm, _good_tool())
    assert result["report_usage"]["valuation_report"] == _expected_total([5])
