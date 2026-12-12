"""
PortfolioHealthSkill — multi-step portfolio overview workflow.

Steps (per subscribed ticker):
  1. get_user_subscriptions — fetch the user's subscribed tickers
  2. For each ticker:
     a. get_ticker_quote     — current price and daily change
     b. get_platform_reports — latest AI recommendation + return scenarios

Synthesizes all results into a portfolio health summary with
overall sentiment (bullish/bearish/mixed) and top movers.

Skill discovery and activation is handled via portfolio-health/SKILL.md
following the agentskills.io standard — the LLM reads the description
and selects this skill; no regex or keyword matching is used.
"""

from __future__ import annotations

from typing import Any

from ai_engine.agent.skill import BaseSkill, SkillResult, SkillSpec, SkillStep
from ai_engine.agent.tools._backend_gateway import backend_gateway
from ai_engine.report_meta import pick_recommendation_meta
from ai_engine.agent.tool import ExecutionContext
from ai_engine.agent.skills._subscriptions import parse_subscribed_tickers


_SPEC = SkillSpec(
    name="portfolio_health",
    version="1.0",
    description=(
        "Run a portfolio health check for the current user: fetch all subscribed tickers, "
        "get live quotes and AI recommendations for each, then synthesize into a portfolio "
        "summary with overall sentiment. Use when the user asks about their portfolio, "
        "watchlist, subscribed stocks, or how their stocks are doing."
    ),
    input_schema={
        "type": "object",
        "properties": {},
        "required": [],
    },
    tags=["portfolio", "user", "overview", "health"],
    uses_tools=["get_user_subscriptions", "get_ticker_quote", "get_platform_reports"],
)


class PortfolioHealthSkill(BaseSkill):
    spec = _SPEC

    def run(
        self,
        ctx: ExecutionContext,
        tool_executor: Any,
        **_,
    ) -> SkillResult:
        steps: list[SkillStep] = []
        n = [0]

        def call(tool_name: str, **kwargs):
            return self.call_tool(tool_executor, ctx, steps, n, tool_name, **kwargs)

        # Step 1: Get subscribed tickers
        subs_result = call("get_user_subscriptions")
        if not subs_result.ok:
            return SkillResult(
                ok=False,
                error={"code": "SUBSCRIPTIONS_FAILED", "message": subs_result.to_str()},
                steps=steps,
            )

        # Parse tickers from subscription output
        tickers = parse_subscribed_tickers(subs_result.to_str())
        if not tickers:
            return SkillResult(
                ok=True,
                data="You have no subscribed stocks yet. Visit the platform to subscribe to tickers.",
                steps=steps,
            )

        # Step 2+: Per-ticker quote + reports
        ticker_data: list[dict] = []
        for ticker in tickers[:10]:  # cap at 10 to avoid huge payloads
            quote_result = call("get_ticker_quote", symbol=ticker)
            reports_result = call("get_platform_reports", ticker=ticker)
            ticker_data.append({
                "ticker": ticker,
                "quote": quote_result.to_str() if quote_result.ok else f"unavailable ({quote_result.to_str()})",
                "reports": reports_result.to_str() if reports_result.ok else f"unavailable ({reports_result.to_str()})",
            })

        # Synthesize
        sections = ["# 🏥 Portfolio Health Check", ""]
        sections.append(f"Analysed **{len(ticker_data)}** subscribed stock(s).\n")

        for td in ticker_data:
            sections.append(f"## {td['ticker']}")
            sections.append(f"**Quote:** {td['quote'][:300]}")
            sections.append(f"**AI Rec:** {_recommendation_text(td['ticker'])}")
            sections.append("")

        return SkillResult(
            ok=True,
            data="\n".join(sections),
            steps=steps,
            metrics={"tool_calls": len(steps), "tickers_analysed": len(ticker_data)},
        )


_NO_REPORT = "no AI report yet"


def _latest_reports(ticker: str) -> dict | None:
    """Return the latest run's report data for ticker, or None when there is no run.

    Reads the same data get_platform_reports does (gateway in-process, public HTTP
    API otherwise). The skill used to search that tool's formatted text for
    "Final Trade Decision" / "AI Recommendation", which the tool never writes, so no
    stock ever showed a call and the model left them out or made them up.
    """
    try:
        gw = backend_gateway()
        latest = gw.get_latest_execution_for_ticker(ticker)
        if not latest:
            return None
        run_id, _date = latest
        return gw.get_reports_with_scores(run_id, execution_type="ticker") or {}
    except (ImportError, RuntimeError):
        from ai_engine.tradingagents.datasources.info_service_client import (
            get_reports,
            is_configured,
        )

        if not is_configured():
            raise
        data = get_reports(ticker)
        if not data:
            return None
        return data.get("reports") or {}


def _recommendation_text(ticker: str) -> str:
    """Text for the "AI Rec" line; never a guessed call."""
    try:
        reports = _latest_reports(ticker.strip().upper())
    except Exception:
        return "AI report unavailable"
    if not reports:
        return _NO_REPORT
    _key, meta = pick_recommendation_meta(reports)
    rec = meta.get("recommendation")
    if not rec:
        # A run whose reports made no call: say so instead of defaulting to HOLD.
        return "latest AI report made no call"
    conf = meta.get("confidence")
    conf_str = ""
    if isinstance(conf, (int, float)) and not isinstance(conf, bool) and conf:
        # Same 0-1 scale and rounding as get_platform_reports.
        conf_str = f" ({conf * 100:.0f}% confidence)"
    return f"{str(rec).strip().upper()}{conf_str}"
