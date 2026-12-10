"""parse_llm_json_object: the one parser for LLM JSON replies (chat agent + watchlist research)."""

from types import SimpleNamespace

import pytest

from ai_engine.agent.graph import _parse_json_object
from ai_engine.processing.llm_json import parse_llm_json_object


def test_plain_json():
    assert parse_llm_json_object('  {"a": 1}\n') == {"a": 1}


def test_fence_at_start():
    assert parse_llm_json_object('```json\n{"a": 1}\n```') == {"a": 1}


def test_sentence_before_fence():
    assert parse_llm_json_object('Here you go:\n```json\n{"a": 1}\n```\nThanks') == {"a": 1}


def test_upper_case_tag():
    assert parse_llm_json_object('```JSON\n{"a": 1}\n```') == {"a": 1}


def test_fence_without_tag():
    assert parse_llm_json_object('```\n{"a": 1}\n```') == {"a": 1}


def test_unclosed_fence_still_parses():
    # The old graph parser accepted a reply whose closing fence was cut off.
    assert parse_llm_json_object('```json\n{"a": 1}') == {"a": 1}


def test_unclosed_fence_after_sentence():
    # Cut off before the closing fence, with text first; old web_research read these.
    assert parse_llm_json_object('Here are the results:\n```json\n{"a": 1}') == {"a": 1}
    assert parse_llm_json_object('Here:\n```\n{"a": 1}') == {"a": 1}


def test_json_fence_preferred_over_earlier_other_fence():
    reply = 'Example:\n```text\nsearch output\n```\n```json\n{"a": 1}\n```'
    assert parse_llm_json_object(reply) == {"a": 1}


def test_backticks_inside_plain_json_value():
    assert parse_llm_json_object('{"a": "use ```x``` here"}') == {"a": "use ```x``` here"}


def test_non_object_raises():
    with pytest.raises(ValueError):
        parse_llm_json_object("[1, 2]")


def test_bad_json_raises():
    with pytest.raises(ValueError):
        parse_llm_json_object("```json\n{not json}\n```")


def test_graph_wrapper_adds_label():
    with pytest.raises(ValueError, match="plan reply"):
        _parse_json_object(SimpleNamespace(content="[1]"), "plan reply")
    assert _parse_json_object(SimpleNamespace(content='```JSON\n{"a": 1}\n```'), "x") == {"a": 1}


def test_web_research_keeps_learnings_on_upper_case_fence():
    from ai_engine.watchlist_consulting.web_research import analyze_search_results

    class _LLM:
        def __init__(self, content):
            self.content = content

        def invoke(self, _messages):
            return SimpleNamespace(content=self.content)

    reply = 'Sure:\n```JSON\n{"learnings": ["x"], "follow_up_questions": ["y"]}\n```'
    out = analyze_search_results("q", [{"title": "t"}], _LLM(reply))
    assert out == {"learnings": ["x"], "follow_up_questions": ["y"]}

    empty = {"learnings": [], "follow_up_questions": []}
    assert analyze_search_results("q", [{"title": "t"}], _LLM("nope")) == empty
    assert analyze_search_results("q", [{"title": "t"}], _LLM("[1]")) == empty
