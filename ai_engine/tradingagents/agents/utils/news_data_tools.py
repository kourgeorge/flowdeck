import json

from langchain_core.tools import tool
from typing import Annotated, Optional

from ...datasources.info_service_client import (
    get_news as get_news_via_service,
    get_reddit_company_social as get_reddit_company_social_via_service,
    get_global_news as get_global_news_via_service,
    get_insider_sentiment as get_insider_sentiment_via_service,
    get_insider_transactions as get_insider_transactions_via_service,
    get_polymarket_sentiment as get_polymarket_sentiment_via_service,
    require_info_service,
)
from .article_fetcher import enrich_articles_with_content


def _format_polymarket_sentiment(ticker: str, data: Optional[dict]) -> str:
    """Format the aggregated Polymarket sentiment dict into a readable summary for the LLM."""
    if not data:
        return (
            f"No Polymarket prediction-market data available for {ticker.upper()} "
            "(service unavailable or no relevant markets)."
        )

    error = data.get("error")
    top_markets = data.get("top_markets") or []
    market_count = data.get("market_count", 0)

    # The backend's outage message (polymarket_service). Missing data is not a
    # neutral signal, so the analyst must not be told to read it as one (T-225).
    if error and not top_markets and "temporarily unavailable" in str(error).lower():
        return (
            f"Polymarket prediction-market data is temporarily unavailable for {ticker.upper()} "
            "(the Polymarket API could not be reached). No prediction-market signal could be "
            "read this run; say it was unavailable rather than drawing any conclusion from it."
        )

    if error and not top_markets:
        return (
            f"No relevant Polymarket prediction markets found for {ticker.upper()}: {error}. "
            "Treat prediction-market signal as neutral / unavailable."
        )

    overall = data.get("overall_sentiment")
    confidence = data.get("confidence")
    trend = data.get("trend") or "unknown"

    # polymarket_service deliberately returns None here: event odds do not establish
    # stock direction, so it no longer infers one. Say so instead of formatting None.
    if isinstance(overall, (int, float)):
        overall_line = f"- Overall sentiment: {overall:.2f} on a 0 (bearish) .. 0.5 (neutral) .. 1 (bullish) scale"
    else:
        overall_line = "- Overall sentiment: not inferred (event odds do not establish stock direction)"
    if isinstance(confidence, (int, float)):
        confidence_line = f"- Confidence: {confidence:.2f} (0..1; driven by trading volume — low volume = weak signal)"
    else:
        confidence_line = "- Confidence: not available"

    lines = [
        f"# Polymarket prediction-market sentiment for {ticker.upper()}",
        "",
        overall_line,
        f"- Trend: {trend}",
        confidence_line,
        f"- Relevant markets found: {market_count}",
        "",
    ]
    # Polymarket went down part-way through the search (T-235): the markets
    # below are real, but the missing keywords could have changed the picture.
    if data.get("partial"):
        lines += [
            "Note: Polymarket became unavailable mid-search, so these results may be "
            "incomplete; do not read the absence of other markets as a signal.",
            "",
        ]
    lines += [
        "Prediction markets aggregate real-money bets and are a forward-looking, "
        "crowd-sourced signal that complements social/Reddit chatter.",
        "",
    ]

    if top_markets:
        lines.append("## Top relevant markets")
        for m in top_markets[:15]:
            question = (m.get("question") or m.get("event_title") or "").strip()
            if not question:
                continue
            prob = m.get("probability")
            change = m.get("change_24h")
            volume = m.get("volume")
            end_date = m.get("end_date") or ""
            parts = []
            # Missing data is shown as n/a so the analyst never reads a
            # placeholder as 50% odds or a flat day.
            if isinstance(prob, (int, float)):
                parts.append(f"prob={prob * 100:.0f}%")
            else:
                parts.append("prob=n/a")
            if isinstance(change, (int, float)):
                parts.append(f"24h Δ={change * 100:+.1f}pp")
            else:
                parts.append("24h Δ=n/a")
            if isinstance(volume, (int, float)) and volume:
                parts.append(f"vol=${volume:,.0f}")
            if end_date:
                parts.append(f"ends {str(end_date)[:10]}")
            meta = ", ".join(parts)
            lines.append(f"- {question}" + (f" ({meta})" if meta else ""))
    else:
        lines.append("No individual markets to display.")

    return "\n".join(lines)


@tool
def get_news(
    ticker: Annotated[str, "Ticker symbol"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """
    Retrieve news data for a given ticker symbol.
    Requires INFO_SERVICE_URL (backend). Agents work only with the backend.
    Args:
        ticker (str): Ticker symbol
        start_date (str): Start date in yyyy-mm-dd format
        end_date (str): End date in yyyy-mm-dd format
    Returns:
        str: A formatted string containing news data. When full-text fetching is
             enabled, each article may include a ``content`` field with the
             best-effort extracted article body (truncated). Articles behind
             paywalls or that fail to fetch keep only their ``title``/``summary``.
    """
    require_info_service()
    raw = get_news_via_service(ticker, start_date, end_date)

    # Best-effort: enrich each article with its full body text. Scoped to this
    # tool (the News & Sentiment analyst) only; the shared backend endpoint is
    # untouched. Any failure degrades silently to headline + summary.
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        articles = data.get("articles") if isinstance(data, dict) else None
        if isinstance(articles, list) and articles:
            enrich_articles_with_content(articles)
            return json.dumps(data)
    except (json.JSONDecodeError, TypeError, AttributeError):
        pass
    return raw


@tool
def get_reddit_company_social(
    ticker: Annotated[str, "Ticker symbol"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
    search_terms: Annotated[
        list[str],
        "Terms to search for in Reddit (e.g. company name and ticker). Get company name from get_quote or get_news first, then pass e.g. ['Apple', 'AAPL'].",
    ],
) -> str:
    """
    Retrieve Reddit social/discussion content for a company from finance subreddits
    (e.g. r/stocks, r/investing, r/wallstreetbets). You must provide search_terms: use get_quote(ticker)
    or get_news to get the company name, then pass a list of terms to look for (e.g. company name and ticker).
    Requires INFO_SERVICE_URL and backend REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET.
    """
    require_info_service()
    try:
        return get_reddit_company_social_via_service(ticker, start_date, end_date, search_terms)
    except Exception as exc:
        if is_service_unavailable(exc):
            return reddit_unavailable_note(ticker)
        raise


def is_service_unavailable(exc: BaseException) -> bool:
    """True for the backend's retryable 503 (an HTTPError from requests' raise_for_status)."""
    return getattr(getattr(exc, "response", None), "status_code", None) == 503


def reddit_unavailable_note(ticker: str) -> str:
    # The backend answers 503 when Reddit can't be read at all (T-365). An empty feed means
    # "quiet", so the analyst must be told plainly this is missing data, not a quiet one.
    return (
        f"Reddit was unavailable for {ticker.upper()} (the Reddit API could not be read this run). "
        "No social signal, not a quiet one: say Reddit was unavailable rather than calling "
        "retail discussion quiet or drawing any conclusion from it."
    )


@tool
def get_polymarket_sentiment(
    ticker: Annotated[str, "Ticker symbol"],
) -> str:
    """
    Retrieve the Polymarket prediction markets relevant to a company/ticker.

    Polymarket is a prediction market where people bet real money on future outcomes,
    so the implied probabilities are a forward-looking, crowd-sourced signal that
    complements social-media discussion. The backend maps the ticker to relevant market
    narratives (company events, sector/industry, macro factors) and scores markets by relevance.
    It does not compute an overall sentiment, confidence or trend: an event probability has
    no stock direction on its own, so read each market separately.

    Returns a formatted summary with:
      - The number of relevant markets found
      - The most relevant individual markets with implied probability, 24h change, and volume
      - Or a note that Polymarket was temporarily unavailable (no signal, not a neutral one)

    Requires INFO_SERVICE_URL (backend). Agents work only with the backend.
    """
    require_info_service()
    data = get_polymarket_sentiment_via_service(ticker)
    return _format_polymarket_sentiment(ticker, data)


@tool
def get_global_news(
    curr_date: Annotated[str, "Current date in yyyy-mm-dd format"],
    look_back_days: Annotated[int, "Number of days to look back"] = 7,
    limit: Annotated[int, "Maximum number of articles to return"] = 5,
    query: Annotated[Optional[str], "Optional search focus (e.g. key risks, inflation)"] = None,
) -> str:
    """
    Retrieve global news data.
    Requires INFO_SERVICE_URL (backend). Agents work only with the backend.
    Args:
        curr_date (str): Current date in yyyy-mm-dd format
        look_back_days (int): Number of days to look back (default 7)
        limit (int): Maximum number of articles to return (default 5)
        query (Optional[str]): Optional focus for the search; vendors may use it to narrow results
    Returns:
        str: A formatted string containing global news data
    """
    require_info_service()
    return get_global_news_via_service(curr_date, look_back_days, limit, query=query)


@tool
def get_insider_sentiment(
    ticker: Annotated[str, "ticker symbol for the company"],
    curr_date: Annotated[str, "current date you are trading at, yyyy-mm-dd"],
) -> str:
    """
    Retrieve insider sentiment information about a company.
    Requires INFO_SERVICE_URL (backend). Agents work only with the backend.
    Args:
        ticker (str): Ticker symbol of the company
        curr_date (str): Current date you are trading at, yyyy-mm-dd
    Returns:
        str: A report of insider sentiment data
    """
    require_info_service()
    return get_insider_sentiment_via_service(ticker, curr_date)


@tool
def get_insider_transactions(
    ticker: Annotated[str, "ticker symbol"],
    curr_date: Annotated[str, "current date you are trading at, yyyy-mm-dd"],
) -> str:
    """
    Retrieve insider transaction information about a company.
    Requires INFO_SERVICE_URL (backend). Agents work only with the backend.
    Args:
        ticker (str): Ticker symbol of the company
        curr_date (str): Current date you are trading at, yyyy-mm-dd
    Returns:
        str: A report of insider transaction data
    """
    require_info_service()
    return get_insider_transactions_via_service(ticker, limit=50)
