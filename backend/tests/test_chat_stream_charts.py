"""chat_stream must turn every CHART_JSON line into a chart event, including
one on the reply's last line (no trailing newline), and must only accept JSON
objects as chart specs."""

import json

from services.chat_service import ChatService


class _FakeAgent:
    def __init__(self, chunks):
        self._chunks = chunks

    def stream(self, messages, **kwargs):
        for chunk in self._chunks:
            yield f"data: {json.dumps({'type': 'token', 'content': chunk})}\n\n"
        yield 'data: {"type":"done","tokens_used":5,"tools_called":0}\n\n'


def _run(monkeypatch, chunks):
    monkeypatch.setattr(
        "services.chat_service._build_system_prompt", lambda *a, **k: "sys"
    )
    svc = ChatService()
    svc._agent = _FakeAgent(chunks)
    events = []
    for raw in svc.chat_stream([{"role": "user", "content": "chart please"}]):
        events.append(json.loads(raw.removeprefix("data: ").strip()))
    return events


def _charts(events):
    return [e["spec"] for e in events if e["type"] == "chart"]


SPEC_A = {"title": "A", "type": "line", "xKey": "d", "yKeys": ["v"], "data": []}
SPEC_B = {"title": "B", "type": "bar", "xKey": "d", "yKeys": ["v"], "data": []}


def test_chart_on_last_line_without_newline(monkeypatch):
    events = _run(monkeypatch, ["Here it is:\n", "CHART_JSON:" + json.dumps(SPEC_A)])
    assert _charts(events) == [SPEC_A]
    assert events[-1]["type"] == "done"


def test_chart_followed_by_newline(monkeypatch):
    events = _run(monkeypatch, ["Here:\nCHART_JSON:" + json.dumps(SPEC_A) + "\n", "Done."])
    assert _charts(events) == [SPEC_A]
    assert events[-1]["type"] == "done"


def test_two_charts_second_on_last_line(monkeypatch):
    events = _run(
        monkeypatch,
        [
            "CHART_JSON:" + json.dumps(SPEC_A) + "\n",
            "and\n",
            "CHART_JSON:" + json.dumps(SPEC_B),
        ],
    )
    assert _charts(events) == [SPEC_A, SPEC_B]
    assert events[-1]["type"] == "done"


def test_non_object_chart_json_is_not_a_chart(monkeypatch):
    events = _run(monkeypatch, ["Text\nCHART_JSON:[1,2]\n", "CHART_JSON:[1,2]"])
    assert _charts(events) == []
    text = "".join(e["content"] for e in events if e["type"] == "token")
    assert text.count("CHART_JSON:[1,2]") == 2


def test_non_object_chart_json_stays_in_cleaned_text():
    from services.chat_service import _extract_chart_specs

    specs, cleaned = _extract_chart_specs("a\nCHART_JSON:[1,2]\nb")
    assert specs == []
    assert "CHART_JSON:[1,2]" in cleaned


def test_follow_ups_after_chart_still_work(monkeypatch):
    events = _run(
        monkeypatch,
        [
            "CHART_JSON:" + json.dumps(SPEC_A) + "\n",
            'FOLLOW_UP_JSON:["More?", "Less?"]',
        ],
    )
    assert _charts(events) == [SPEC_A]
    assert events[-1]["type"] == "done"
    assert events[-1]["follow_up_questions"] == ["More?", "Less?"]


def test_last_line_and_middle_lines_follow_the_same_rules(monkeypatch):
    # The last line goes through the same drain as every other line, so a
    # follow-up line mid-reply and one on the last line are handled alike,
    # and the chart event always comes before done.
    mid = _run(
        monkeypatch,
        ['FOLLOW_UP_JSON:["More?"]\n', "CHART_JSON:" + json.dumps(SPEC_A)],
    )
    assert [e["type"] for e in mid if e["type"] != "token"] == ["chart", "done"]
    assert _charts(mid) == [SPEC_A]
    assert mid[-1]["follow_up_questions"] == ["More?"]


def test_reply_ending_in_newline_adds_nothing_at_done(monkeypatch):
    events = _run(monkeypatch, ["CHART_JSON:" + json.dumps(SPEC_A) + "\n"])
    assert _charts(events) == [SPEC_A]
    assert events[-1] == {
        "type": "done",
        "tokens_used": 5,
        "tools_called": 0,
        "follow_up_questions": [],
    }
