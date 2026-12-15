"""
One SEC tool call must not hand the model a whole filing.

The SEC prompt tells the model to rebuild 20-F/40-F sections with get_sec_toc
plus read_sec_lines, so big reads are expected. On a 5.3M-char filing,
read_sec_lines(1, 10**9) returned the entire filing and
grep(max_results=100000, context=50) built a 440 MB string, both of which
overflow the model's context. The tools now clamp their inputs, page
read_sec_lines in 400-line steps, and cut any final text at a fixed limit.

The explorer cache is filled directly; no network.
"""
import pytest

from ai_engine.tradingagents.agents.utils import sec_explorer_tools as tools
from ai_engine.tradingagents.agents.utils.sec_file_explorer import SECFilingExplorer

T = "ACME"
F = "10-K"


def _big_filing() -> str:
    lines = []
    for item in range(1, 21):
        lines.append("Item 1. Business" if item == 1 else f"Item {item}. Section number {item}")
        for n in range(2000):
            lines.append(
                f"Line {n} of item {item}: we compete with rivals, revenue growth, "
                f"market share, pricing pressure, sole source supplier, TAM of $5 billion market. "
                + "padding " * 20
            )
    return "\n".join(lines)


def _install(monkeypatch, text, form="10-K"):
    tools._clear_explorer_cache()
    explorer = SECFilingExplorer(text, {"form": form, "filing_date": "2026-02-01"})
    monkeypatch.setitem(tools._explorers, (T, form), explorer)
    return explorer


@pytest.fixture
def big(monkeypatch):
    explorer = _install(monkeypatch, _big_filing())
    assert len(explorer.text) > 5_000_000
    yield explorer
    tools._clear_explorer_cache()


def _call(tool, **kwargs):
    return tool.invoke({"ticker": T, "form": F, **kwargs})


def test_every_tool_stays_under_limit_for_huge_inputs(big):
    outputs = {
        "grep": _call(tools.grep_sec_filing, pattern="revenue", context=50, max_results=100000),
        "section": _call(tools.read_sec_section, section="business", max_chars=10**9),
        "toc": _call(tools.get_sec_toc),
        "stats": _call(tools.get_sec_stats),
        "lines": _call(tools.read_sec_lines, start=1, end=10**9),
        "competitors": _call(tools.extract_competitors),
        "tam": _call(tools.extract_tam_disclosures),
        "customers": _call(tools.extract_customer_concentration),
        "porter": _call(tools.extract_porter_signals),
    }
    for name, out in outputs.items():
        assert len(out) <= tools.MAX_TOOL_OUTPUT_CHARS, name


def test_grep_clamps_context_and_results(big):
    out = _call(tools.grep_sec_filing, pattern="revenue", context=50, max_results=100000)
    assert f"{tools.MAX_GREP_RESULTS} matches" in out
    # context is clamped to 10 lines after the first match (filing line 2).
    first = out.split("Match 2")[0]
    assert "Line 10 of item 1:" in first
    assert "Line 11 of item 1:" not in first


def test_read_sec_section_caps_max_chars(big):
    out = _call(tools.read_sec_section, section="business", max_chars=10**9)
    assert len(out) <= tools.MAX_SECTION_CHARS + 200


def test_read_sec_lines_pages_by_400(monkeypatch):
    text = "\n".join(f"row {i}" for i in range(1, 5001))
    _install(monkeypatch, text)
    try:
        out = _call(tools.read_sec_lines, start=1, end=10**9)
        body, _, note = out.rpartition("\n\n")
        assert body.split("\n") == [f"row {i}" for i in range(1, 401)]
        assert "continue from line 401" in note
        nxt = _call(tools.read_sec_lines, start=401, end=10**9)
        assert nxt.startswith("row 401\n")
        assert "continue from line 801" in nxt
        # The last page ends at the filing's end with no continue note.
        last = _call(tools.read_sec_lines, start=4801, end=10**9)
        assert last.split("\n")[-1] == "row 5000"
        assert "continue from" not in last
    finally:
        tools._clear_explorer_cache()


def test_read_sec_lines_negative_end_is_capped(monkeypatch):
    # get_lines slices lines[start-1:end], so end=-1 used to return the
    # whole filing past every limit. It now means "to the end", paged.
    text = "\n".join(f"row {i}" for i in range(1, 5001))
    _install(monkeypatch, text)
    try:
        for start in (1, -5):
            out = _call(tools.read_sec_lines, start=start, end=-1)
            body, _, note = out.rpartition("\n\n")
            assert body.split("\n") == [f"row {i}" for i in range(1, 401)]
            assert "continue from line 401" in note
        # Empty ranges still return nothing, as before.
        assert _call(tools.read_sec_lines, start=5, end=0) == ""
        assert _call(tools.read_sec_lines, start=10, end=3) == ""
        assert _call(tools.read_sec_lines, start=6000, end=7000) == ""
    finally:
        tools._clear_explorer_cache()


def test_read_sec_lines_with_huge_lines_pages_by_chars(monkeypatch):
    text = "\n".join(f"row {i} " + "x" * 1000 for i in range(1, 401))
    _install(monkeypatch, text)
    try:
        out = _call(tools.read_sec_lines, start=1, end=400)
        assert len(out) <= tools.MAX_TOOL_OUTPUT_CHARS
        assert "continue from line" in out
        # The note names the first line not shown.
        shown = out.count("row ")
        assert f"continue from line {shown + 1}" in out
    finally:
        tools._clear_explorer_cache()


def test_small_calls_unchanged(monkeypatch):
    text = "\n".join([
        "Item 1. Business",
        "We compete with Microsoft (Azure).",
        "Our competitors include several large cloud providers.",
        "Item 1A. Risk Factors",
        "Intense competition may cause pricing pressure.",
    ])
    explorer = _install(monkeypatch, text)
    try:
        assert _call(tools.read_sec_lines, start=2, end=3) == explorer.get_lines(2, 3)
        out = _call(tools.grep_sec_filing, pattern="compet", context=1, max_results=2)
        assert out.startswith("grep 'compet' - 2 matches:")
        assert "Match 1 (Line 2):" in out
        assert "  Item 1. Business" in out
        assert "note:" not in out.lower()
        assert _call(tools.extract_competitors) == explorer.extract_competitors()
    finally:
        tools._clear_explorer_cache()
