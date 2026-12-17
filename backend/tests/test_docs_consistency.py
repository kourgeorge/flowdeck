"""Guards against docs that recommend an unsupported database or a wrong host."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = sorted((ROOT / "docs").glob("*.md"))

# Real host names only. File names such as flowdeck.db or flowdeck.sh are fine.
_TLDS = "com|net|org|io|ai|app|dev|co|xyz|info|us|uk|cloud|tech"
_HOST = re.compile(rf"\bflowdeck\.({_TLDS})\b", re.IGNORECASE)


def test_docs_do_not_use_postgresql_urls():
    bad = [p.name for p in DOCS if "postgresql://" in p.read_text(encoding="utf-8")]
    assert not bad, f"SQLite is the only supported database: {bad}"


def test_only_flowdeck_biz_host_is_named():
    files = DOCS + [ROOT / "backend" / "SKILL.md", ROOT / "backend" / "api_docs.py"]
    bad = []
    for path in files:
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _HOST.search(line):
                bad.append(f"{path.name}:{n}")
    assert not bad, f"Wrong flowdeck host (use flowdeck.biz): {bad}"


def test_architecture_lists_every_chat_tool():
    # The chat graph builds its tool list with get_all_lc_tools, not ALL_TOOLS;
    # the doc once copied ALL_TOOLS and missed six tools, including
    # update_user_memory, which writes to the user's memory.
    from ai_engine.agent.lc_tools import get_all_lc_tools

    text = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    names = [t.name for t in get_all_lc_tools(user_id=1, db=object())]
    assert "update_user_memory" in names
    missing = [n for n in names if f"`{n}`" not in text]
    assert not missing, f"Chat tools missing from docs/ARCHITECTURE.md: {missing}"


_ENDPOINT = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/api/[^\s`?\]\"')<]*)")

# Endpoints that docs openly describe as ideas, not as part of the API today.
_PROPOSED = {
    ("STOCK_DEEP_RESEARCH.md", "POST", "/api/deep-research/start"),  # "Optional: API endpoint"
    ("STOCK_DEEP_RESEARCH.md", "GET", "/api/deep-research/{research_id}"),
    ("TOKEN_MANAGEMENT_IMPROVEMENTS.md", "POST", "/api/admin/tokens/adjust"),  # improvement list
}


def _doc_path(url: str) -> str:
    # Docs write path params as {key_id} or :id; turn both into a plain segment.
    return re.sub(r"\{[^}]*\}|:[A-Za-z_]\w*", "x", url.rstrip("/.,;:"))


def _route_regex(path: str) -> re.Pattern:
    # A route param matches any one segment, so doc examples like /ticker/AAPL fit.
    parts = re.split(r"(\{[^}]*\})", path)
    body = "".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts)
    return re.compile(body + r"/?\Z")


def test_docs_name_only_real_endpoints():
    # Diagrams once showed PUT/export chat routes and POST /api/analysis/generate,
    # none of which exist. Plans and dated reviews describe past or future states.
    import main

    real = []
    for route in main.app.routes:
        for method in getattr(route, "methods", None) or ():
            real.append((method, _route_regex(route.path)))

    bad = []
    for path in DOCS:
        if path.name.startswith("CODEBASE_REVIEW_") or path.name.endswith("_PLAN.md"):
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for method, url in _ENDPOINT.findall(line):
                if (path.name, method, url) in _PROPOSED:
                    continue
                doc = _doc_path(url)
                if not any(m == method and rx.match(doc) for m, rx in real):
                    bad.append(f"{path.name}:{n} {method} {url}")
    assert not bad, f"Docs name endpoints that don't exist: {bad}"


def test_relative_markdown_links_resolve():
    # T-530 split routers/data_api.py into a folder and three docs kept
    # linking the old file.
    files = [ROOT / "README.md", ROOT / "frontend" / "README.md",
             ROOT / "backend" / "SKILL.md"]
    files += [p for p in DOCS if not p.name.startswith("CODEBASE_REVIEW_")]
    link = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
    bad = []
    for path in files:
        in_code = False
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("```"):
                in_code = not in_code
            if in_code:
                continue
            for target in link.findall(line):
                if re.match(r"^([a-z][a-z0-9+.-]*:|#|/)", target, re.I):
                    continue
                rel = target.split("#")[0].split("?")[0]
                if rel and not (path.parent / rel).exists():
                    bad.append(f"{path.relative_to(ROOT)}:{n} -> {target}")
    assert not bad, f"Broken relative links: {bad}"
