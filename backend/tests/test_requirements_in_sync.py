"""requirements.txt must be an exact, pinned copy of uv.lock.

pip installs (and docker/backend.Dockerfile, which runs
`pip install -r requirements.txt`) never read uv.lock. When requirements.txt
had bare names, pip resolved fastapi 0.166, whose nested include_router routes
blind the admin redaction in backend/api_docs.py, and it pulled python-jose /
ecdsa back in after T-175 removed them. These tests read files only: no
network, no uv.
"""

import re
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 (still allowed by requires-python); tomli is in the lock there
    import tomli as tomllib

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCK_PATH = REPO_ROOT / "uv.lock"
REQ_PATH = REPO_ROOT / "requirements.txt"

REGEN_CMD = "uv export --frozen --no-hashes --no-dev --no-emit-project -o requirements.txt"
HINT = (
    "requirements.txt is out of sync with uv.lock. Regenerate it from the repo root with:\n"
    f"    {REGEN_CMD}\n"
    "and keep the 'GENERATED FROM uv.lock' header at the top."
)

# Exactly `name[extras]==version` plus an optional environment marker.
_PIN_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[A-Za-z0-9._,-]+\])?"
    r"==(?P<version>[A-Za-z0-9.+!_-]+)\s*(?:;\s*(?P<marker>.+))?$"
)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock():
    with LOCK_PATH.open("rb") as f:
        return tomllib.load(f)


def _locked_versions() -> dict[str, set[str]]:
    # One name can be locked at several versions (split by python marker,
    # e.g. starlette 1.7.0 for <3.11 and 1.10.0 for >=3.11).
    out: dict[str, set[str]] = {}
    for pkg in _lock()["package"]:
        if "version" in pkg:
            out.setdefault(_norm(pkg["name"]), set()).add(pkg["version"])
    return out


def _root_package() -> dict:
    roots = [p for p in _lock()["package"] if "virtual" in p.get("source", {}) or "editable" in p.get("source", {})]
    assert len(roots) == 1, f"expected exactly one project package in uv.lock, found {len(roots)}"
    return roots[0]


def _requirement_lines() -> list[str]:
    lines = []
    for raw in REQ_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(line)
    return lines


def _pins() -> dict[str, set[str]]:
    pins: dict[str, set[str]] = {}
    for line in _requirement_lines():
        m = _PIN_RE.match(line)
        assert m, f"not an exact `name==version` pin: {line!r}\n{HINT}"
        pins.setdefault(_norm(m["name"]), set()).add(m["version"])
    return pins


def test_header_says_generated():
    head = REQ_PATH.read_text(encoding="utf-8").splitlines()[:20]
    assert any("generated" in h.lower() and "uv.lock" in h for h in head), HINT
    assert any(REGEN_CMD in h for h in head), HINT


def test_only_plain_pins_no_options_urls_or_editables():
    # Every non-comment line must be a registry pin. `-e .`, `--index-url`,
    # `--extra-index-url`, `git+` and direct URLs would let pip fetch code
    # that uv.lock never vetted.
    for line in _requirement_lines():
        assert not line.startswith("-"), f"pip option not allowed: {line!r}\n{HINT}"
        assert "://" not in line and "@" not in line.split(";")[0], f"direct URL not allowed: {line!r}\n{HINT}"
        assert _PIN_RE.match(line), f"not an exact `name==version` pin: {line!r}\n{HINT}"


def test_every_pin_matches_the_lock():
    locked = _locked_versions()
    pins = _pins()
    for name, versions in sorted(pins.items()):
        assert name in locked, f"{name} is in requirements.txt but not in uv.lock\n{HINT}"
        extra = versions - locked[name]
        assert not extra, f"{name}=={sorted(extra)} but uv.lock has {sorted(locked[name])}\n{HINT}"


def test_every_runtime_dependency_is_present():
    pins = _pins()
    root = _root_package()
    direct = {_norm(d["name"]) for d in root.get("dependencies", [])}
    must_have = direct | {"fastapi", "starlette", "pyjwt"}
    missing = sorted(must_have - set(pins))
    assert not missing, f"missing from requirements.txt: {missing}\n{HINT}"

    # Each direct dependency locked at several versions (per python marker)
    # must have every one of those versions, not just one.
    locked_direct: dict[str, set[str]] = {}
    for d in root.get("dependencies", []):
        if "version" in d:
            locked_direct.setdefault(_norm(d["name"]), set()).add(d["version"])
    for name, versions in sorted(locked_direct.items()):
        assert versions <= pins[name], f"{name}: lock has {sorted(versions)}, requirements.txt has {sorted(pins[name])}\n{HINT}"


def test_dev_only_packages_are_absent():
    dev = {_norm(d["name"]) for d in _root_package().get("dev-dependencies", {}).get("dev", [])}
    runtime = {_norm(d["name"]) for d in _root_package().get("dependencies", [])}
    leaked = sorted((dev - runtime) & set(_pins()))
    assert not leaked, f"dev-only packages in requirements.txt: {leaked}\n{HINT}"


def test_fastapi_is_0_136():
    # backend/api_docs.py admin redaction only works on 0.136.x; see
    # backend/tests/test_starlette_floor.py.
    versions = _pins().get("fastapi", set())
    assert versions, f"fastapi missing\n{HINT}"
    for v in versions:
        assert v.startswith("0.136."), f"fastapi=={v} must be 0.136.x\n{HINT}"


def test_removed_insecure_packages_are_absent():
    # python-jose (and its ecdsa dependency) were dropped for PyJWT in T-175.
    pins = _pins()
    for bad in ("python-jose", "ecdsa"):
        assert bad not in pins, f"{bad} must not be in requirements.txt\n{HINT}"
