"""SKILL.md must tell agents that market movers answer 503 when Yahoo is down (T-282, T-288)."""

from __future__ import annotations

from pathlib import Path

import api_docs

SKILL = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()


def test_skill_md_names_market_movers():
    assert "/api/data/market-movers" in SKILL


def test_skill_md_names_the_market_data_503():
    # Movers take no ticker, so "any endpoint that looks up a ticker" alone would leave agents reading the
    # outage as a hard failure or as "no movers today".
    assert api_docs.QUOTE_PROVIDER_UNAVAILABLE_DETAIL in SKILL


def test_skill_md_says_movers_503_is_not_no_movers():
    assert "no movers today" in SKILL
