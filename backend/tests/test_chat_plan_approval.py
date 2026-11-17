"""Long-horizon chat plans are shown and then run in the same turn.

The approval step used to scan the original request for words like "no" or
"ok" as substrings, so "economy", "another" or "Nokia" cancelled the plan,
while other requests ran anyway after asking a question nobody could answer
(each chat turn starts from fresh state)."""
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage

import ai_engine.agent.lc_tools as lc_tools
from ai_engine.agent.graph import (
    build_graph,
    plan_approval_node,
    planning_node,
    route_after_planning,
)


class FakeLLM:
    def __init__(self, replies):
        self._replies = list(replies)

    def invoke(self, _messages):
        return SimpleNamespace(content=self._replies.pop(0))


@pytest.fixture(autouse=True)
def _no_tools(monkeypatch):
    monkeypatch.setattr(lc_tools, "get_all_lc_tools", lambda **kw: [])


def _next_nodes_after_approval():
    graph = build_graph([]).get_graph()
    return sorted(e.target for e in graph.edges if e.source == "plan_approval")


def _plan_and_present(request):
    llm = FakeLLM([
        json.dumps({"complexity": "long-horizon"}),
        json.dumps({"todos": [{"id": 1, "description": "Gather data"}]}),
    ])
    state = {"messages": [HumanMessage(content=request)], "user_id": 1, "db": None}
    planned = planning_node(state, {"configurable": {"llm": llm}})
    assert route_after_planning(planned) == "plan_approval"
    state = {**state, **planned, "messages": state["messages"] + planned["messages"]}
    return plan_approval_node(state, {})


def test_plan_approval_always_continues_to_execution():
    # A plain edge: nothing in the request can send the turn to END here.
    assert _next_nodes_after_approval() == ["skill_router"]


@pytest.mark.parametrize("word", ["economy", "another", "Nokia"])
def test_letters_inside_words_do_not_change_the_outcome(word):
    with_word = _plan_and_present(f"Research the {word} and build me a long-term plan")
    without = _plan_and_present("Research and build me a long-term plan")
    for out in (with_word, without):
        assert out["planning_phase"] == "executing"
        assert out["plan_approved"] is True
    assert with_word["messages"][0].content == without["messages"][0].content


def test_plan_is_shown_without_asking_a_question_it_cannot_wait_for():
    out = _plan_and_present(
        "Build a 5-year plan for my portfolio and compare it with the S&P 500"
    )
    (msg,) = out["messages"]
    assert isinstance(msg, AIMessage)
    assert "Gather data" in msg.content
    assert "?" not in msg.content
    assert "proceed" not in msg.content.lower()
