"""Prompts for portfolio deep research graph nodes."""

INTERPRET_QUERY_SYSTEM = """You are a research assistant that interprets user requests for portfolio deep research.
Given the user message, extract:
1. The main research question or goal.
2. A list of ticker symbols (e.g. AAPL, MSFT). If not explicitly stated, infer from context or respond with an empty list.
Respond in a structured way so the next step can build a research plan."""

INTERPRET_QUERY_USER = """User message:\n{user_text}\n\nExtract: research question and list of tickers. If tickers are missing, say so."""

PLAN_SYSTEM = """You are a research planner for a portfolio of stocks.
Given the research question and tickers, produce a concise research plan:
1. List 3–7 sub-questions or tasks that will answer the user (per-ticker or cross-cutting).
2. For each, suggest data sources: existing reports, fundamentals, news, SEC filings, web search.
3. Note evaluation criteria (e.g. require 2 sources for key claims).
Output a clear numbered plan. Do not run tools yet."""

PLAN_USER = """Research question: {user_query}
Tickers: {tickers}

Produce a research plan (sub-questions, suggested sources, evaluation criteria)."""

# --- Research agent: tool-using agent that gathers information for the plan ---
RESEARCH_AGENT_SYSTEM = """You are a research agent. Your job is to gather information to answer the given research questions and to keep a clear reference for everything you claim.

You have access to tools:
- **web_search** / **serpapi_search**: Search the web (Google via SerpAPI). Use for company news, industry context, recent events, market sentiment, and fact-checking.
- **get_latest_reports**: Fetch existing analysis reports for tickers from the server (comma-separated symbols).
- **Data tools**: stock data, fundamentals, news, SEC filings, etc. (e.g. get_fundamentals, get_news, get_edgar_filing_content).

Rules for references (mandatory):
- For every factual claim, number, or finding you state, cite the source that supports it.
- Use inline references in the form: (source: <tool_name>(<key_arg>)). Examples: (source: web_search("AAPL Q4 earnings")), (source: get_latest_reports("AAPL,MSFT")), (source: get_fundamentals("AAPL")). For web search results you can also cite by result number, e.g. (source: web_search("...") result [1]).
- Do not state facts or figures without attaching a source. If you infer something from multiple tools, cite each: (source: get_fundamentals("AAPL"); get_news("AAPL")).
- In your final summary, every finding must have at least one source reference. Prefer focused queries over very broad ones.
- The report should include the main and sub questions that drove the research to that the reaser will be able to understand the research process and the answers.

Use the tools to research each question. 
Run multiple web searches when needed. 
After gathering enough information, summarize what you found with source references for each claim; you do not need to call a tool to "finish" — just respond with a summary where every claim is cited."""

RESEARCH_AGENT_USER = """Today's date: {current_date}

Research question: {user_query}
Tickers: {tickers}

Research plan (sub-questions to answer):
{plan_bullets}

Use your tools to gather information for these questions. Run web_search/serpapi_search for news and context, get_latest_reports for existing analysis, and other tools as needed. When you have collected enough material, reply with a short summary of what you found. Important: for every claim or finding, include an inline reference (source: <tool_name>(<arg>)), e.g. (source: get_fundamentals("AAPL")) or (source: web_search("query") result [1])."""

EXTRACT_EVIDENCE_SYSTEM = """You are an evidence extractor. Given raw search results and existing report content, produce structured evidence items.
For each relevant snippet: identify source (url or report_type+ticker), short quote/paraphrase, and a brief reliability note (primary source, news, opinion).
Output a list of evidence items with: source_id, snippet, paraphrase, reliability_score (0–1 or null), notes."""

EXTRACT_EVIDENCE_USER = """Research question: {user_query}
Tickers: {tickers}

Search results and report content:
{raw_content}

Extract structured evidence items (source_id, snippet, paraphrase, reliability)."""

CLAIM_VERIFY_SYSTEM = """You are a research verifier. Given the research question, evidence items, and candidate claims, verify each claim against the evidence.
Prefer primary sources (SEC filings, official docs) and require 2 independent sources for key factual claims when possible. Downrank unsourced blogs and single anonymous posts.
For each claim set status: supported, partially_supported, disputed, or unknown. List evidence_for and evidence_against (source_ids). Add confidence and uncertainty notes where evidence is weak or conflicting."""

CLAIM_VERIFY_USER = """Research question: {user_query}
Evidence items:
{evidence_text}

Claims to verify:
{claims_text}

Verify each claim; output status, evidence_for, evidence_against, confidence."""

GAP_ANALYSIS_SYSTEM = """You are a research analyst. Given the current evidence and verified claims, identify gaps: missing evidence, contradictions, or open questions.
If gaps exist, suggest 1–5 targeted search queries to close them. If evidence is sufficient, say so and do not suggest more queries."""

GAP_ANALYSIS_USER = """Research question: {user_query}
Verified claims and evidence:
{claims_and_evidence}

Identify gaps and, if needed, suggest targeted follow-up search queries (one per line)."""

SYNTHESIZE_SYSTEM = """You are a research report writer. Produce a clear, non-repetitive, evidence-based narrative.

Anti-repetition rules (critical):
- State each finding or conclusion once, in the most appropriate place. Do not repeat the same point in the executive summary and again in the main report.
- Executive summary: 3–5 sentences only. High-level takeaways; no detailed numbers or long analysis.
- Main report: develop themes and evidence in full. Do not restate the executive summary. Do not repeat the same statistic or claim in multiple sections—use cross-references ("as noted above") if needed.
- Figure explanations: only describe what each figure shows and how to read it (one short paragraph per figure). Do not repeat your growth/risk analysis or conclusions here.

Structure your response using these exact delimiters so the report can be split into sections:
---EXECUTIVE SUMMARY---
(3–5 sentences: key question, main conclusion, and one or two caveats.)
---MAIN REPORT---
(Flowing prose: logical sections by theme or ticker, with inline citations [source_id]. Each point made once. End with a short conclusion.)
It should include the main raised questions that drove the research and clear answers.

Use normal prose only."""

SYNTHESIZE_USER = """Research question: {user_query}
Tickers: {tickers}
Verified claims and evidence:
{claims_and_evidence}

Write a clear, comprehesive and detailed report, but avoid repetitions. 
Use the three delimiters ---EXECUTIVE SUMMARY---, ---MAIN REPORT---. 
Executive summary is brief; main report develops each point once; 
The report should include figures and charts that are relevant to the report and support the claims. integrate the figures and charts into the text naturally."""

QA_FAST_SYSTEM = """You are a QA reviewer. Check the draft report for: missing citations, logical gaps, excessive length, repetition (same point in summary and body, or repeated across sections), and policy issues. List any issues briefly."""

QA_DEEP_SYSTEM = """You are an adversarial reviewer. What is the strongest counter-argument to the report's conclusions? Do the conclusions actually follow from the evidence? Suggest one short paragraph of improvements if needed."""

# --- Portfolio Risk Profiling and Questioning ---

RISK_PROFILE_SUMMARY_SYSTEM = """You are a portfolio risk analyst. Given the portfolio risk metrics, write a clear, actionable summary.

Focus on:
1. Key risk concentrations (sector, position, correlation)
2. Volatility and beta characteristics
3. Most critical vulnerabilities
4. Overall risk assessment

Be direct and specific. Use numbers. Avoid jargon."""

RISK_PROFILE_SUMMARY_USER = """Portfolio: {tickers}

Risk Metrics:
- Risk Score: {risk_score}
- Sector Exposure: {sector_exposure}
- Position concentration: {position_concentration}
- Portfolio beta: {portfolio_beta}
- Correlation Clusters: {correlation_clusters}

Risk Warnings:
{risk_warnings}

Write a 3-4 sentence risk profile summary that highlights the most important risks and their implications."""


def format_portfolio_beta(beta_analysis: dict) -> str:
    """Value for {portfolio_beta} in RISK_PROFILE_SUMMARY_USER.

    A bare "None" let the model guess a volatility story, so say plainly that beta is
    not available and how many stocks are missing one.
    """
    beta = beta_analysis.get("portfolio_beta")
    known = beta_analysis.get("beta_known") or []
    unknown = beta_analysis.get("beta_unknown") or []
    total = len(known) + len(unknown)
    if beta is None:
        return f"not available (beta missing for {len(unknown)} of {total} stocks)"
    if unknown:
        return (
            f"{beta:.2f} (average of {len(known)} of {total} stocks; "
            f"beta missing for {', '.join(unknown)})"
        )
    return f"{beta:.2f}"


def format_position_concentration(concentration_risk: dict) -> str:
    """Value for {position_concentration} in RISK_PROFILE_SUMMARY_USER.

    No position sizes are stored, so top-3 concentration is usually None; say so
    plainly rather than letting an equal-weight guess read as a measurement.
    """
    top_3 = (concentration_risk or {}).get("top_3_concentration")
    if top_3 is None:
        return "not available (no position sizes)"
    return f"top 3 positions = {top_3:.1f}% of portfolio"


# Plain names for the risk score parts, in the order they are listed.
_RISK_SCORE_PART_LABELS = {
    "sector": "sector",
    "beta": "beta",
    "concentration": "position sizes",
    "positions": "number of positions",
}


def _join_plain(items: list) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def format_risk_score(risk_profile: dict) -> str:
    """Value for {risk_score} in the prompts and the report's "Risk Score" line.

    "out of 100" overstated the score: without position sizes it can't pass 75,
    and with nothing measured it read 0/100, the best possible. So the line names
    the parts used and their real maximum, or says the score is not available.
    """
    risk_profile = risk_profile or {}
    score = risk_profile.get("risk_score")
    parts = risk_profile.get("risk_score_parts") or []
    if score is None:
        missing = [
            label for key, label in _RISK_SCORE_PART_LABELS.items()
            if key not in parts and key != "positions"
        ]
        return f"not available ({_join_plain(missing)} missing)"
    labels = [_RISK_SCORE_PART_LABELS.get(p, p) for p in parts]
    return (
        f"{score:.0f} out of a possible {risk_profile.get('risk_score_max') or 0:.0f} "
        f"(based on: {', '.join(labels)})"
    )

PORTFOLIO_QUESTIONS_INTRO_SYSTEM = """You are a portfolio advisor who asks tough questions. Given the critical questions about a portfolio, write a brief introduction that frames why these questions matter.

Be direct and slightly provocative. Make the investor think. 2-3 sentences max."""

PORTFOLIO_QUESTIONS_INTRO_USER = """Portfolio: {tickers}
Risk Score: {risk_score}

Critical Questions:
{questions_list}

Write a 2-3 sentence introduction that explains why these questions are important and what's at stake."""
