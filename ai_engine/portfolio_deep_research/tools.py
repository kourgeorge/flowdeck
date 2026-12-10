"""Tools for portfolio deep research: data layer, reports API, SerpAPI."""

from __future__ import annotations

import json
import os
from typing import Any, List, Optional

from langchain_core.tools import tool

from ai_engine import serpapi_client
from ai_engine.report_meta import pick_recommendation_meta

from ai_engine.tradingagents.agents.utils.core_stock_tools import get_ticker_data
from ai_engine.tradingagents.agents.utils.technical_indicators_tools import get_indicators
from ai_engine.tradingagents.agents.utils.fundamental_data_tools import (
    get_fundamentals,
    get_balance_sheet,
    get_cashflow,
    get_income_statement,
)
from ai_engine.tradingagents.agents.utils.news_data_tools import (
    get_news,
    get_global_news,
    get_insider_transactions,
)
from ai_engine.tradingagents.agents.utils.edgar_tools import get_edgar_filing_content


def _info_service_base() -> Optional[str]:
    url = os.environ.get("INFO_SERVICE_URL", "").strip().rstrip("/")
    return url or None


# POST /api/data/reports/batch requires a signed-in user. This CLI agent has no
# login, so without a user API key every call got 401 and the run went on as if
# no platform reports existed.
MISSING_API_KEY_NOTE = "FLOWDECK_API_KEY not set: existing platform reports will not be used"
REPORTS_UNAVAILABLE_NOTE = "reports could not be loaded"


def reports_api_key() -> Optional[str]:
    key = os.environ.get("FLOWDECK_API_KEY", "").strip()
    return key or None


def reports_auth_headers() -> dict:
    """Headers for the reports API; empty when FLOWDECK_API_KEY is not set."""
    key = reports_api_key()
    return {"Authorization": f"Bearer {key}"} if key else {}


def redact_api_key(text: str) -> str:
    """Strip the API key from an error text before it is logged or shown."""
    key = reports_api_key()
    return text.replace(key, "***") if key else text


def describe_reports_error(exc: Exception) -> str:
    import urllib.error

    if isinstance(exc, urllib.error.HTTPError):
        msg = f"HTTP {exc.code}"
        if exc.code == 401:
            msg += " (FLOWDECK_API_KEY was refused)"
    else:
        msg = f"{type(exc).__name__}: {exc}"
    return redact_api_key(msg)[:300]


# --- get_latest_reports: fetch existing deep-agent reports from backend ---


@tool
def get_latest_reports(tickers: str) -> str:
    """
    Fetch the latest analysis reports for the given tickers from the server.
    Input: comma-separated ticker symbols (e.g. 'AAPL,MSFT,GOOGL').
    Use this to load existing deep-agent reports (market, news, fundamentals, SEC, investment_plan, final_trade_decision) before doing further research.
    """
    import urllib.parse
    import urllib.request

    base = _info_service_base()
    if not base:
        raise ValueError(
            "INFO_SERVICE_URL is not set. Set it to your Flowdeck backend URL (e.g. http://localhost:8002) to load reports."
        )
    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()][:50]
    if not ticker_list:
        raise ValueError("No tickers provided. Use comma-separated symbols, e.g. AAPL,MSFT.")

    headers = reports_auth_headers()
    if not headers:
        return MISSING_API_KEY_NOTE

    url = f"{base}/api/data/reports/batch"
    data = json.dumps({"tickers": ticker_list}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for name, value in headers.items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            out = json.loads(resp.read().decode())
    except Exception as e:  # noqa: BLE001
        # Say it plainly so the model does not read a failed call as "no reports exist".
        return f"{', '.join(ticker_list)}: {REPORTS_UNAVAILABLE_NOTE} ({describe_reports_error(e)})."

    result = out.get("tickers") or {}
    lines = []
    for t in ticker_list:
        info = result.get(t) or {}
        report_date = info.get("report_date")
        reports = info.get("reports") or {}
        if not report_date or not reports:
            lines.append(f"{t}: No reports found.")
            continue
        types = list(reports.keys())
        takeaways = []
        for data in reports.values():
            kt = (data or {}).get("key_takeaways") or []
            if kt:
                takeaways.extend(kt[:2])
        # Same pick as the ticker page, watchlist, chat and figures, so the AI is not
        # told an old final_trade_decision call that the rest of the app does not show.
        _rec_key, rec_meta = pick_recommendation_meta(reports)
        rec = rec_meta.get("recommendation") or "—"
        lines.append(
            f"{t} (run {report_date}): {', '.join(types)}. Recommendation: {rec}. "
            + ("Key takeaways: " + "; ".join(takeaways[:3]) if takeaways else "")
        )
    return "\n".join(lines)


# --- serpapi_search: web search ---


def _make_serpapi_search(api_key: Optional[str] = None) -> Any:
    """Build the serpapi_search tool; a None key means SERPAPI_KEY is read at call time."""

    @tool
    def serpapi_search(
        query: str,
        num_results: int = 8,
    ) -> str:
        """
        Search the web using Google via SerpAPI. Use for company news, industry context, recent events, and cross-checking claims.
        Returns title, snippet, and URL for each result.
        """
        return serpapi_client.format_results(
            serpapi_client.search(query, num_results=num_results, api_key=api_key)
        )

    return serpapi_search


serpapi_search = _make_serpapi_search()


# --- Data tools: reuse tradingagents when available ---




def get_data_tools() -> List[Any]:
    """Return list of LangChain tools for stock/fundamentals/news/EDGAR from tradingagents.agents.utils."""
    tools: List[Any] = []

        
    tools.extend([
            get_ticker_data,
            get_indicators,
            get_fundamentals,
            get_balance_sheet,
            get_cashflow,
            get_income_statement,
            get_news,
            get_global_news,
            get_insider_transactions,
        ])
    
    tools.append(get_edgar_filing_content)
    return tools


def get_all_tools(config: Optional[Any] = None) -> List[Any]:
    """
    Return all tools for the portfolio research graph: data tools (tradingagents)
    + get_latest_reports + serpapi_search.
    """
    tools: List[Any] = []
    tools.extend(get_data_tools())
    tools.append(get_latest_reports)
    # PortfolioDeepResearchConfig.serpapi_key (from configurable or env) wins over the env var.
    key = getattr(config, "serpapi_key", None)
    tools.append(_make_serpapi_search(key) if key else serpapi_search)
    return tools
