"""Shared completion criteria for workers and administrative reruns."""

# One row per analyst: (analyst key, report key, score key, score label, agent
# display name). The in-app runner and the standalone runner used to type this
# table out separately and drifted (the standalone one lost the Valuation
# Analyst), so a new analyst is added here and nowhere else.
ANALYST_REPORTS = (
    ("market", "market_report", "market_score", "Market Score", "Market Analyst"),
    ("social", "sentiment_report", "sentiment_score", "Sentiment Score", "News & Sentiment Analyst"),
    ("fundamentals", "fundamentals_report", "fundamentals_score", "Fundamentals Score", "Fundamentals Analyst"),
    ("technical", "technical_report", "technical_score", "Technical Score", "Technical Analyst"),
    ("sec", "sec_report", "sec_score", "SEC Score", "SEC Analyst"),
    ("valuation", "valuation_report", "valuation_score", "Valuation Score", "Valuation Analyst"),
)
REPORT_KEYS = {a: r for a, r, _s, _l, _n in ANALYST_REPORTS}
REPORT_TO_ANALYST = {r: a for a, r, _s, _l, _n in ANALYST_REPORTS}
AGENT_NAMES = {a: n for a, _r, _s, _l, n in ANALYST_REPORTS}


def missing_reports(reports, analysts=(), *, legacy=False):
    present = {r.report_type for r in reports if r.content and r.content.strip()}
    required = {REPORT_KEYS[a] for a in analysts if a in REPORT_KEYS}
    if not (legacy and "final_trade_decision" in present):
        required.add("trader_investment_plan")
    return required - present
