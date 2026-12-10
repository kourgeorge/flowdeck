"""Keep the "Data-layer keys" list in docs/CACHE_LAYER.md in step with market.py.

T-259 fixed the list, then T-271 and T-274 bumped historical, analyst and
insider_transactions within hours and the doc went stale again because nothing
checked it. These tests only read files; they never import market.py, so they
need no data gateway or env vars.
"""

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC_PATH = REPO_ROOT / "docs" / "CACHE_LAYER.md"
MARKET_PATH = REPO_ROOT / "backend" / "data_layer" / "market.py"
SECTION_HEADING = "### Data-layer keys"
FIX_HINT = (
    "Update docs/CACHE_LAYER.md whenever you bump a cache version in "
    "backend/data_layer/market.py."
)


def parse_doc_keys(markdown: str) -> list[tuple[int, str]]:
    """Return (line_number, key) for each bullet's first backticked key in the section."""
    lines = markdown.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == SECTION_HEADING)
    except StopIteration:
        raise ValueError(f"{SECTION_HEADING!r} heading not found") from None
    keys = []
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if line.startswith("#"):
            break
        if not line.lstrip().startswith("- "):
            continue
        match = re.search(r"`([^`]+)`", line)
        if match:
            keys.append((i + 1, match.group(1)))
    return keys


def literal_prefix(key: str) -> str:
    """The fixed text before the first placeholder, e.g. 'analyst:v8:'."""
    return key.split("{", 1)[0]


def _leading_literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.split("{", 1)[0]
    if isinstance(node, ast.JoinedStr):
        first = node.values[0] if node.values else None
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
        return ""
    return None


def code_key_prefixes(tree: ast.AST) -> set[str]:
    """Leading literal text of every string / f-string under ``tree``."""
    prefixes = set()
    for node in ast.walk(tree):
        prefix = _leading_literal(node)
        if prefix:
            prefixes.add(prefix)
    return prefixes


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in {MARKET_PATH}")


def find_stale_keys(doc_keys, module_prefixes, news_prefixes) -> list[str]:
    """Doc keys whose literal prefix no code key starts with exactly.

    Exact match on the leading literal, not startswith: the stale
    'historical:{ticker}' has prefix 'historical:', which would wrongly pass a
    startswith check against the real 'historical:v2:'.
    """
    problems = []
    for line_no, key in doc_keys:
        prefix = literal_prefix(key)
        pool = news_prefixes if prefix.startswith("news:") else module_prefixes
        if prefix not in pool:
            problems.append(
                f"docs/CACHE_LAYER.md line {line_no}: `{key}` (prefix {prefix!r}) "
                f"matches no cache key built in market.py"
            )
    return problems


# --- real files -------------------------------------------------------------


def _real_inputs():
    doc_keys = parse_doc_keys(DOC_PATH.read_text(encoding="utf-8"))
    tree = ast.parse(MARKET_PATH.read_text(encoding="utf-8"))
    news = code_key_prefixes(_function(tree, "_news_cache_key"))
    return doc_keys, code_key_prefixes(tree), news


def test_doc_lists_data_layer_keys():
    doc_keys, _, _ = _real_inputs()
    # Guards against the parser silently finding nothing and the sync test passing vacuously.
    assert len(doc_keys) >= 5, f"Parsed only {doc_keys} under {SECTION_HEADING!r}"


def test_every_doc_key_is_built_by_market_py():
    doc_keys, module_prefixes, news_prefixes = _real_inputs()
    problems = find_stale_keys(doc_keys, module_prefixes, news_prefixes)
    assert not problems, "\n".join(problems) + "\n" + FIX_HINT


def test_news_cache_key_function_builds_news_prefix():
    _, _, news_prefixes = _real_inputs()
    assert "news:" in news_prefixes, "_news_cache_key no longer starts its key with 'news:'"


# --- parser and matcher edge cases (inline synthetic input) -----------------


def test_parse_doc_keys_missing_heading_raises():
    with pytest.raises(ValueError):
        parse_doc_keys("# Title\n\n- `analyst:v8:{ticker}`\n")


def test_parse_doc_keys_empty_section_returns_nothing():
    assert parse_doc_keys(f"{SECTION_HEADING}\n\nNo list here.\n### Next\n- `x:{{y}}`\n") == []


def test_parse_doc_keys_stops_at_next_heading_and_skips_plain_bullets():
    md = (
        f"intro\n{SECTION_HEADING}\n\n- `a:v1:{{t}}`\n- bullet without code\n"
        "- `b:{t}` — `extra` ignored\n### Processing-layer keys\n- `platform:x:{t}`\n"
    )
    assert parse_doc_keys(md) == [(4, "a:v1:{t}"), (6, "b:{t}")]


def test_literal_prefix_without_placeholder_is_whole_key():
    assert literal_prefix("static_key") == "static_key"


def test_matcher_rejects_old_version():
    tree = ast.parse('k = f"analyst:v8:{t}"')
    problems = find_stale_keys([(161, "analyst:v6:{ticker}")], code_key_prefixes(tree), set())
    assert len(problems) == 1 and "line 161" in problems[0]


def test_matcher_rejects_unversioned_prefix_when_code_is_versioned():
    tree = ast.parse('k = f"historical:v2:{t}:{p}"')
    assert find_stale_keys([(156, "historical:{ticker}:{period}")], code_key_prefixes(tree), set())


def test_matcher_checks_news_only_against_news_function():
    module = code_key_prefixes(ast.parse('k = f"news:{t}"'))
    assert find_stale_keys([(157, "news:{ticker}")], module, set())
    assert not find_stale_keys([(157, "news:{ticker}")], set(), {"news:"})
