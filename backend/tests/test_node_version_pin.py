"""Keep the frontend's Node version pin consistent across Docker, package.json and docs.

react-router 7 and marked 16 need Node >=20, and katex's commander 15.1 needs
>=22.12, so the Docker image was failing on node:18 while the docs still said
"Node.js 18+". These checks read files only.
"""

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

SETUP_DOCS = [
    REPO / "README.md",
    REPO / "frontend" / "README.md",
    REPO / "docker" / "README.md",
    *sorted((REPO / "docs").glob("DEPLOYMENT*.md")),
]

# Matches "Node.js 18", "Node 18+", "Node.js 20", "setup_18.x", "setup_20.x".
OLD_NODE = re.compile(r"\bNode(?:\.js)?\s+(?:18|20)\b|setup_(?:18|20)\.x", re.IGNORECASE)


def test_dockerfile_uses_node_22():
    text = (REPO / "docker" / "frontend.Dockerfile").read_text()
    images = re.findall(r"^FROM\s+(node:\S+)", text, re.MULTILINE)
    assert images, "no node base image found in docker/frontend.Dockerfile"
    for image in images:
        assert image.startswith("node:22"), image


def test_package_json_engines_node():
    pkg = json.loads((REPO / "frontend" / "package.json").read_text())
    assert pkg.get("engines", {}).get("node") == ">=22.12"


def test_setup_docs_do_not_name_old_node():
    for doc in SETUP_DOCS:
        if not doc.exists():
            continue
        hits = OLD_NODE.findall(doc.read_text())
        assert not hits, f"{doc.relative_to(REPO)} still names {hits}"
