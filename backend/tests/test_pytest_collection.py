"""A bare `pytest` from the repo root must only collect backend/tests.

scripts/test_*.py and the root test_delete_user.py / test_valuation_analyst.py
are manual tools that hit live services; testpaths keeps pytest off them.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def test_pytest_testpaths_is_backend_tests_only():
    config = tomllib.loads(PYPROJECT.read_text())
    assert config["tool"]["pytest"]["ini_options"]["testpaths"] == ["backend/tests"]
