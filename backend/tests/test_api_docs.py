import api_docs


def _ws_section():
    text = api_docs.API_DESCRIPTION
    start = text.index("### WebSocket: live analysis progress")
    return text[start : text.index("### SSE: chat stream")]


def test_progress_frame_does_not_promise_chunk():
    section = _ws_section()
    progress_row = next(l for l in section.splitlines() if l.startswith("| `progress`"))
    assert "plus `reports`" in progress_row
    assert "There is no `chunk` field" in progress_row
    assert "string form of the raw step" not in section


def test_live_limits_are_documented():
    section = _ws_section()
    assert "live_trace" in section and "prompts, tool arguments, tool output" in section
    assert "fixed short text" in section
    assert "Tool called." in section and "is reasoning" in section
    assert "/status" in section
