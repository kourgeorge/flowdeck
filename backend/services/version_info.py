"""Which version of the backend is running (shown in the admin page).

Worked out once at startup. Never includes paths, remote URLs or secrets.
"""

import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

UNKNOWN = "unknown"
_REPO_DIR = Path(__file__).resolve().parents[2]
_STARTED_AT = datetime.now(timezone.utc).isoformat()


def _git(*args: str) -> Optional[str]:
    # git may be missing (Docker image) or the folder may not be a checkout.
    try:
        out = subprocess.run(
            ["git", *args], cwd=_REPO_DIR, capture_output=True, text=True, timeout=3, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


def _pyproject_version() -> str:
    try:
        text = (_REPO_DIR / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return UNKNOWN
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else UNKNOWN


def compute_version_info() -> dict:
    commit = (os.getenv("FLOWDECK_COMMIT") or "").strip()[:12] or _git("rev-parse", "--short", "HEAD") or UNKNOWN
    date = (os.getenv("FLOWDECK_COMMIT_DATE") or "").strip() or _git("show", "-s", "--format=%cI", "HEAD") or UNKNOWN
    branch = (os.getenv("FLOWDECK_BRANCH") or "").strip() or _git("rev-parse", "--abbrev-ref", "HEAD") or UNKNOWN
    status = _git("status", "--porcelain", "--untracked-files=no")
    dirty = None
    if commit != UNKNOWN and not os.getenv("FLOWDECK_COMMIT"):
        # status is None when git failed; empty output (clean) is also None from _git,
        # so ask again via a distinct marker only if git itself works.
        dirty = bool(status) if _git("rev-parse", "HEAD") else None
    return {
        "version": (os.getenv("FLOWDECK_VERSION") or "").strip() or _pyproject_version(),
        "commit": commit,
        "commit_date": date,
        "branch": branch,
        "dirty": dirty,
        "started_at": _STARTED_AT,
    }


_cached: Optional[dict] = None


def get_version_info() -> dict:
    """Computed on first use (the app calls this at startup) and then reused."""
    global _cached
    if _cached is None:
        _cached = compute_version_info()
    return _cached
