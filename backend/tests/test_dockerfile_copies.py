"""Guard: every backend package the server imports must be copied into the image.

docker/backend.Dockerfile copies backend/ folder by folder, so a new package
is silently left out of the image. That happened with backend/utils/ (added in
T-371): the image built fine and then died at startup with
ModuleNotFoundError: No module named 'utils'.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = REPO_ROOT / "backend"
DOCKERFILE = REPO_ROOT / "docker" / "backend.Dockerfile"

# Folders that hold .py files but are not needed by the running server:
# - tests/: the pytest suite, never run inside the image.
# - scripts/: one-off CLI tools run by hand from a checkout; no app module
#   imports them (checked with grep for "from scripts" / "import scripts").
# - __pycache__/: bytecode caches, not source.
SKIPPED = {"tests", "scripts", "__pycache__"}


def _runtime_python_dirs():
    return sorted(
        d.name
        for d in BACKEND.iterdir()
        if d.is_dir()
        and d.name not in SKIPPED
        and not d.name.startswith(".")
        and any(p.suffix == ".py" for p in d.rglob("*.py"))
    )


def _copied_backend_dirs(text):
    copies_all = re.search(r"^\s*COPY\s+backend/?\s", text, re.MULTILINE)
    dirs = set(re.findall(r"^\s*COPY\s+backend/([^/\s*]+)/", text, re.MULTILINE))
    return bool(copies_all), dirs


def test_every_runtime_backend_package_is_copied_into_the_image():
    copies_all, copied = _copied_backend_dirs(DOCKERFILE.read_text())
    if copies_all:
        return
    missing = [d for d in _runtime_python_dirs() if d not in copied]
    assert not missing, (
        f"docker/backend.Dockerfile has no 'COPY backend/<dir>/' line for: {missing}"
    )


def test_guard_finds_known_packages():
    # If the folder scan broke and found nothing, the main test would pass
    # for the wrong reason.
    found = _runtime_python_dirs()
    assert "routers" in found and "services" in found
