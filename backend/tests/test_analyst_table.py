"""The shared analyst table must keep producing the maps both runners relied on."""
from config import ALL_ANALYSTS
from services.analysis_outputs import (
    AGENT_NAMES,
    ANALYST_REPORTS,
    REPORT_KEYS,
    REPORT_TO_ANALYST,
)


def test_report_keys_match_previous_values():
    assert REPORT_KEYS == dict(
        market="market_report",
        social="sentiment_report",
        fundamentals="fundamentals_report",
        technical="technical_report",
        sec="sec_report",
        valuation="valuation_report",
    )


def test_report_to_analyst_is_inverse():
    assert REPORT_TO_ANALYST == {
        "market_report": "market",
        "sentiment_report": "social",
        "fundamentals_report": "fundamentals",
        "technical_report": "technical",
        "sec_report": "sec",
        "valuation_report": "valuation",
    }


def test_agent_names_match_previous_values():
    assert AGENT_NAMES == {
        "market": "Market Analyst",
        "social": "News & Sentiment Analyst",
        "fundamentals": "Fundamentals Analyst",
        "technical": "Technical Analyst",
        "sec": "SEC Analyst",
        "valuation": "Valuation Analyst",
    }


def test_score_keys_and_labels_match_previous_values():
    assert [(r, s, l) for _a, r, s, l, _n in ANALYST_REPORTS] == [
        ("market_report", "market_score", "Market Score"),
        ("sentiment_report", "sentiment_score", "Sentiment Score"),
        ("fundamentals_report", "fundamentals_score", "Fundamentals Score"),
        ("technical_report", "technical_score", "Technical Score"),
        ("sec_report", "sec_score", "SEC Score"),
        ("valuation_report", "valuation_score", "Valuation Score"),
    ]


def test_every_configured_analyst_has_a_row():
    keys = [row[0] for row in ANALYST_REPORTS]
    assert len(keys) == len(set(keys))
    assert set(ALL_ANALYSTS) <= set(keys)
