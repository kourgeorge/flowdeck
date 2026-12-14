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
