"""
Turn an LLM reply into a JSON object.

The chat agent and watchlist research used to each have their own parser, and
each failed on replies the other handled: "```JSON" in upper case, a sentence
before the fence ("Here you go:\n```json ..."), or an unknown language tag.
Both now go through `parse_llm_json_object`.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict

# Closed fenced blocks. A block tagged json (any case) is tried before the
# others: watchlist research replies sometimes put a ```text example ahead of
# the ```json answer, and the old web_research parser looked for ```json first.
_JSON_FENCE_RE = re.compile(r"```json[a-zA-Z0-9_-]*\s*(.*?)```", re.S | re.I)
_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*(.*?)```", re.S)
# A reply cut off before its closing fence (e.g. hit max_tokens after the JSON
# ended), possibly with a sentence before the fence; both old parsers read these.
_OPEN_JSON_FENCE_RE = re.compile(r"```json[a-zA-Z0-9_-]*\s*(.*)$", re.S | re.I)
_OPEN_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*(.*)$", re.S)


def _candidates(text: str):
    # Plain JSON first: a bare object whose string values contain ``` must
    # not be cut at the inner fence.
    yield text
    for pattern in (_JSON_FENCE_RE, _FENCE_RE):
        for match in pattern.finditer(text):
            yield match.group(1).strip()
    for pattern in (_OPEN_JSON_FENCE_RE, _OPEN_FENCE_RE):
        match = pattern.search(text)
        if match is not None:
            yield match.group(1).strip()


def parse_llm_json_object(content: str) -> Dict[str, Any]:
    """
    Parse an LLM reply that should hold one JSON object.

    Tries the whole reply, then fenced blocks (json-tagged first), then an
    unclosed fence; the first piece that is a JSON object wins.

    Raises ValueError (json.JSONDecodeError is a subclass) on bad JSON or on
    valid JSON that is not an object.
    """
    text = (content or "").strip()
    error: ValueError | None = None
    for candidate in _candidates(text):
        try:
            result = json.loads(candidate)
        except json.JSONDecodeError as exc:
            error = error or exc
            continue
        if isinstance(result, dict):
            return result
        error = error or ValueError(f"not a JSON object: {type(result).__name__}")
    raise error or ValueError("empty reply")
