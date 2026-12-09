"""Guard against real FlowDeck API keys being committed to the repo.

scripts/test_api_key.py once carried two live keys as env-var fallbacks and
they were pushed to GitHub. Keys are "fd_live_" + secrets.token_urlsafe(32)
(backend/models/db_models.py), i.e. exactly 43 url-safe characters after the
prefix, so anything with that shape in a tracked file is treated as a leak.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

KEY_RE = re.compile(r"fd_live_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])")

# Known doc placeholders that happen to have the real key shape. Kept empty on
# purpose: prefer changing a doc example to something obviously fake.
ALLOWED: set[str] = set()

# Large generated lock files never hold keys and slow the scan down.
SKIP_NAMES = {"uv.lock", "package-lock.json"}


def _tracked_files() -> list[Path]:
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pytest.skip("not a git repository")
    return [REPO_ROOT / p for p in out.decode("utf-8", "replace").split("\0") if p]


def find_key_leaks(paths: list[Path], root: Path = REPO_ROOT) -> list[str]:
    leaks = []
    for path in paths:
        if path.name in SKIP_NAMES or not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data:
            continue  # binary
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if "fd_live_" not in text:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in KEY_RE.finditer(line):
                if m.group(0) in ALLOWED:
                    continue
                rel = path.relative_to(root)
                # Only the first 12 chars ("fd_live_" + 4) so the failure
                # output itself never re-leaks a key.
                leaks.append(f"{rel}:{lineno}: {m.group(0)[:12]}...")
    return leaks


def test_no_committed_api_keys():
    leaks = find_key_leaks(_tracked_files())
    assert not leaks, "Committed fd_live_ API key(s) found:\n" + "\n".join(leaks)


def test_detector_flags_key_shaped_value(tmp_path):
    fake = "fd_live_" + "A" * 43
    leak = tmp_path / "leak.py"
    leak.write_text(f'KEY = "{fake}"\n')
    short = tmp_path / "short.md"
    short.write_text("fd_live_" + "A" * 42 + "\n")
    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"\0" + fake.encode())

    leaks = find_key_leaks([leak, short, binary], root=tmp_path)
    assert leaks == ["leak.py:1: fd_live_AAAA..."]
    assert fake not in leaks[0]


def test_script_exits_without_api_key():
    env = {k: v for k, v in os.environ.items() if k != "FLOWDECK_API_KEY"}
    # Point any accidental request at a closed local port so the test can
    # never reach the real server, even if the guard regresses.
    env["FLOWDECK_API_URL"] = "http://127.0.0.1:9"
    env["HTTP_PROXY"] = env["HTTPS_PROXY"] = "http://127.0.0.1:9"
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "test_api_key.py")],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0
    assert "FLOWDECK_API_KEY" in proc.stderr
    # It must stop before running any of the endpoint checks.
    assert "Test 1" not in proc.stdout
