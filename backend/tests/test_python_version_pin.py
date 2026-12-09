""".python-version and pyproject's requires-python must both say Python 3.11.

Production's .venv is built by `uv sync`, which picks the interpreter from
.python-version. While that file said 3.10, the server ran 3.10.22 and the
lock had to keep 3.10-only fallbacks: filelock 4.1.0 and soupsieve 2.10, both
with open advisories (their fixed releases need 3.11+, soupsieve 3.11.5+).
If one file moves without the other, either uv refuses to sync or the lock
quietly grows those vulnerable fallbacks again.
"""

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _requires_python() -> str:
    with (REPO_ROOT / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)["project"]["requires-python"]


def test_python_version_file_is_3_11():
    pinned = (REPO_ROOT / ".python-version").read_text(encoding="utf-8").strip()
    assert pinned == "3.11", f".python-version is {pinned!r}, expected '3.11'"


def test_requires_python_is_3_11():
    # 3.11.5, not plain 3.11: soupsieve's fixed releases need 3.11.5+, and a
    # ">=3.11" floor makes uv keep soupsieve 2.10 for 3.11.0-3.11.4.
    spec = _requires_python()
    assert re.fullmatch(r">=3\.11(\.\d+)?", spec), f"requires-python is {spec!r}, expected '>=3.11[.x]'"


def test_python_version_and_requires_python_agree():
    pinned = (REPO_ROOT / ".python-version").read_text(encoding="utf-8").strip()
    floor = _requires_python().removeprefix(">=")
    assert floor.split(".")[:2] == pinned.split(".")[:2], (
        f".python-version {pinned!r} and requires-python {floor!r} name different Python minor versions"
    )


def test_lock_has_no_python_3_10_entries():
    lock = (REPO_ROOT / "uv.lock").read_text(encoding="utf-8")
    assert "python_full_version < '3.11'" not in lock, "uv.lock still resolves for Python 3.10; run `uv lock`"
