"""planning_node must fall back to a simple turn when the model returns valid
JSON of the wrong shape, instead of crashing the chat turn."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

import ai_engine.agent.lc_tools as lc_tools
from ai_engine.agent.graph import planning_node

# web_research imports its siblings (pipeline_schemas) by bare name.
_WC = Path(__file__).resolve().parents[2] / "ai_engine" / "watchlist_consulting"
if str(_WC) not in sys.path:
    sys.path.insert(0, str(_WC))

from web_research import analyze_search_results  # noqa: E402


class FakeLLM:
    def __init__(self, replies):
        self._replies = list(replies)

    def invoke(self, _messages):
        return SimpleNamespace(content=self._replies.pop(0))


def _run(replies):
    state = {"messages": [HumanMessage(content="Research the whole sector")], "user_id": 1, "db": None}
    return planning_node(state, {"configurable": {"llm": FakeLLM(replies)}})


@pytest.fixture(autouse=True)
def _no_tools(monkeypatch):
    monkeypatch.setattr(lc_tools, "get_all_lc_tools", lambda **kw: [])


@pytest.mark.parametrize("reply", ['["long-horizon"]', '"simple"', "42"])
def test_non_object_complexity_reply_falls_back_to_simple(reply):
    out = _run([reply])
    assert out["task_type"] == "simple"
    assert out["planning_phase"] == "executing"


def test_plan_without_explanation_still_awaits_approval():
    plan = {"todos": [{"id": 1, "description": "Gather data"}]}
    out = _run([json.dumps({"complexity": "long-horizon"}), json.dumps(plan)])
    assert out["task_type"] == "long-horizon"
    assert out["planning_phase"] == "awaiting_approval"
    assert out["todo_list"][0]["status"] == "pending"


@pytest.mark.parametrize(
    "plan_reply",
    [
        json.dumps({"todos": [], "explanation": "nothing"}),
        json.dumps(["step one"]),
        json.dumps({"todos": "do stuff"}),
        json.dumps({"todos": ["not an object"]}),
    ],
)
def test_unusable_plan_falls_back_to_simple(plan_reply):
    out = _run([json.dumps({"complexity": "long-horizon"}), plan_reply])
    assert out["task_type"] == "simple"
    assert out["planning_phase"] == "executing"


def test_analyze_search_results_list_reply_does_not_raise():
    results = [{"title": "t", "snippet": "s", "url": "u", "domain": "d"}]
    out = analyze_search_results("q", results, llm=FakeLLM(['["a", "b"]']))
    assert out == {"learnings": [], "follow_up_questions": []}
