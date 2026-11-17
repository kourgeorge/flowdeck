"""The skill router must fall back to the normal tool-calling path when the
model returns JSON of the wrong shape, instead of crashing the chat turn."""
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from ai_engine.agent.graph import (
    _parse_json_object,
    route_after_skill_node,
    route_after_skill_router,
    skill_node,
    skill_router_node,
)


class FakeLLM:
    def __init__(self, reply):
        self._reply = reply

    def invoke(self, _messages):
        return SimpleNamespace(content=self._reply)


def _route(reply):
    state = {"messages": [HumanMessage(content="Compare AAPL and MSFT")]}
    return skill_router_node(state, {"configurable": {"llm": FakeLLM(reply)}})


@pytest.mark.parametrize(
    "reply",
    [
        json.dumps({"skill": "compare_stocks", "args": ["AAPL", "MSFT"]}),
        json.dumps({"skill": "compare_stocks", "args": "AAPL,MSFT"}),
        json.dumps({"skill": ["stock_deep_dive"]}),
        json.dumps({"skill": 42, "args": {}}),
        json.dumps(["compare_stocks"]),
        "not json at all",
    ],
)
def test_bad_skill_reply_falls_back(reply):
    out = _route(reply)
    assert out == {"skill_used": None, "skill_args": {}}
    assert route_after_skill_router(out) == "react_agent"


def test_valid_skill_reply_selects_skill_with_args():
    reply = json.dumps({"skill": "compare_stocks", "args": {"tickers": ["AAPL", "MSFT"]}})
    out = _route(reply)
    assert out == {"skill_used": "compare_stocks", "skill_args": {"tickers": ["AAPL", "MSFT"]}}
    assert route_after_skill_router(out) == "skill_node"


def test_fenced_valid_reply_still_selects_skill():
    reply = '```json\n{"skill": "stock_deep_dive", "args": {"ticker": "AAPL"}}\n```'
    out = _route(reply)
    assert out == {"skill_used": "stock_deep_dive", "skill_args": {"ticker": "AAPL"}}


@pytest.mark.parametrize(
    "skill_used, skill_args",
    [
        ("compare_stocks", ["AAPL", "MSFT"]),
        (["stock_deep_dive"], {}),
        (7, {}),
    ],
)
def test_skill_node_bad_shape_falls_back_without_raising(skill_used, skill_args):
    state = {"skill_used": skill_used, "skill_args": skill_args, "user_id": None, "db": None}
    out = skill_node(state, {"configurable": {}})
    assert out == {"skill_used": None}
    assert route_after_skill_node(out) == "react_agent"


# The planner and the skill router share one reply parser; it must accept the
# fence styles models actually use and reject anything that isn't an object.
@pytest.mark.parametrize(
    "content",
    [
        '{"skill": "x", "args": {}}',
        '```\n{"skill": "x", "args": {}}\n```',
        '```json\n{"skill": "x", "args": {}}\n```',
    ],
)
def test_parse_json_object_accepts_plain_and_fenced(content):
    reply = SimpleNamespace(content=content)
    assert _parse_json_object(reply, "skill reply") == {"skill": "x", "args": {}}


def test_parse_json_object_rejects_non_object():
    with pytest.raises(ValueError, match="skill reply is not a JSON object: list"):
        _parse_json_object(SimpleNamespace(content='["x"]'), "skill reply")


def test_parse_json_object_rejects_bad_json():
    with pytest.raises(json.JSONDecodeError):
        _parse_json_object(SimpleNamespace(content="not json"), "skill reply")
