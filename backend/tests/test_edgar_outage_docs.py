"""SKILL.md must tell agents what the SEC EDGAR outage and a real non-filer look like (T-283, T-286)."""

from __future__ import annotations

from pathlib import Path

import api_docs

SKILL = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()


def test_skill_md_names_the_edgar_503():
    # Agents read SKILL.md, not the code; without the exact text they treat sec.gov being down as "no filings".
    assert api_docs.EDGAR_UNAVAILABLE_DETAIL in SKILL


def test_skill_md_names_the_edgar_not_found_answer():
    # On the EDGAR routes "not a filer" is a 200 with this error, not a 404, so "only a 404" would mislead.
    assert "Ticker not found in SEC EDGAR" in SKILL
