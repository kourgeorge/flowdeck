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

# First fenced block anywhere in the reply, with any (or no) language tag.
_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*(.*?)```", re.S)
# A reply cut off before its closing fence (e.g. hit max_tokens mid-reply
# but after the JSON ended); the old graph parser accepted these.
_OPEN_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*(.*)$", re.S)


def parse_llm_json_object(content: str) -> Dict[str, Any]:
    """
    Parse an LLM reply that should hold one JSON object.

    Raises ValueError (json.JSONDecodeError is a subclass) on bad JSON or on
    valid JSON that is not an object.
    """
    text = (content or "").strip()
    try:
        # Plain JSON first: a bare object whose string values contain ```
        # must not be cut at the inner fence.
        result = json.loads(text)
    except json.JSONDecodeError:
        match = _FENCE_RE.search(text) or _OPEN_FENCE_RE.match(text)
        if match is None:
            raise
        result = json.loads(match.group(1).strip())
    if not isinstance(result, dict):
        raise ValueError(f"not a JSON object: {type(result).__name__}")
    return result
