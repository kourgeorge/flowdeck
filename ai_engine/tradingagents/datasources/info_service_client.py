"""
Client for the Information Fetcher Service API.

When INFO_SERVICE_URL (or config info_service_url) is set, agent tools use this
client to fetch data from the platform backend, ensuring consistent data and
a single source of truth.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

try:
    import requests
except ImportError:
    requests = None

_url_override: Optional[str] = None


def set_info_service_url(url: Optional[str]) -> None:
    """Set the info service URL (e.g. from TradingAgentsGraph config). Overrides env and default_config."""
    global _url_override
    _url_override = (url or "").strip().rstrip("/") or None


def _get_info_service_base_url() -> Optional[str]:
    """Base URL for the info service (e.g. http://localhost:8002)."""
    url = os.getenv("INFO_SERVICE_URL", "").strip()
    if url:
        return url.rstrip("/")
    if _url_override:
        return _url_override
    try:
        from ..default_config import DEFAULT_CONFIG
        url = (DEFAULT_CONFIG.get("info_service_url") or "").strip()
        if url:
            return url.rstrip("/")
    except Exception:
        pass
    # Fall back to BACKEND_URL (same server; .env.example says INFO_SERVICE_URL defaults to it)
    url = os.getenv("BACKEND_URL", "").strip()
    return url.rstrip("/") if url else None


def _get(
    session: Optional[requests.Session],
    base_url: str,
    path: str,
    params: Optional[Dict] = None,
    timeout: int = 60,
    headers: Optional[Dict[str, str]] = None,
) -> Any:
    """
    Make HTTP GET request to info service.
    
    Args:
        session: Optional requests session for connection pooling
        base_url: Base URL of the info service
        path: API endpoint path
        params: Query parameters
        timeout: Request timeout in seconds (default 60s, increased from 30s to handle data-intensive operations)
    """
    if requests is None:
        raise RuntimeError("requests is required for info service client; install with: pip install requests")
    url = urljoin(base_url + "/", path.lstrip("/"))
    kwargs: Dict[str, Any] = {"params": params, "timeout": timeout}
    if headers:
        kwargs["headers"] = headers
    r = (session or requests).get(url, **kwargs)
    r.raise_for_status()
    ct = r.headers.get("Content-Type", "")
    if "application/json" in ct:
        return r.json()
    return r.text


class QuoteUnavailable(RuntimeError):
    """The data service could not be reached or answered 5xx for a quote."""


def get_quote(
    ticker: str,
    base_url: Optional[str] = None,
    raise_on_outage: bool = False,
) -> Optional[Dict[str, Any]]:
    """Fetch quote from info service. Returns dict or None if not found.

    With raise_on_outage=True, a timeout, connection error or HTTP 5xx (the
    backend's 503 for a Yahoo outage) raises QuoteUnavailable, so chat does not
    tell the user a ticker "has no quote" during an outage (404 still returns None).
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    try:
        return _get(None, base_url, f"/api/data/quote/{ticker.upper()}")
    except Exception as exc:
        if raise_on_outage and _is_outage(exc):
            raise QuoteUnavailable(f"quote for {ticker.upper()}: {exc}") from exc
        return None


def get_news(ticker: str, start_date: str, end_date: str, base_url: Optional[str] = None, lookback_days: int = 7) -> str:
    """Fetch recent Yahoo search results and respect the requested inclusive dates."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    start = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    if start >= end:
        raise ValueError("start_date must be on or before end_date")
    days = max(lookback_days, (datetime.now(timezone.utc) - start).days + 1)
    params = {"ticker": ticker.upper(), "lookback_days": min(max(days, 1), 90)}
    data = _get(None, base_url, "/api/data/news", params=params, timeout=90)
    if isinstance(data, dict):
        if data.get("error"):
            raise RuntimeError(data["error"])
        articles = [a for a in data.get("articles", [])
                    if start.timestamp() <= (a.get("published_timestamp") or 0) < end.timestamp()]
        data = {**data, "articles": articles, "count": len(articles)}
        return json.dumps(data)
    return data


def get_reddit_company_social(
    ticker: str,
    start_date: str,
    end_date: str,
    search_terms: List[str],
    base_url: Optional[str] = None,
) -> str:
    """Fetch Reddit company social/discussion feed from info service. search_terms from agent (e.g. company name + ticker from get_quote)."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    if not search_terms or not [t for t in search_terms if t and str(t).strip()]:
        raise ValueError("search_terms is required (e.g. company name and ticker from get_quote/get_news)")
    params = {"start_date": start_date, "end_date": end_date, "search_terms": ",".join(str(t).strip() for t in search_terms if str(t).strip())}
    data = _get(None, base_url, f"/api/data/reddit-company-social/{ticker.upper()}", params=params)
    if isinstance(data, dict) and "data" in data:
        return data["data"] if isinstance(data["data"], str) else json.dumps(data["data"])
    return str(data)


def get_insider_transactions(
    ticker: str,
    base_url: Optional[str] = None,
    limit: int = 50,
) -> str:
    """Fetch insider transactions from info service. Returns JSON string."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    data = _get(None, base_url, f"/api/data/insider-transactions/{ticker.upper()}", params={"limit": limit}, timeout=90)
    if isinstance(data, dict):
        return json.dumps(data)
    return str(data)


def get_ticker_data(ticker: str, start_date: str, end_date: str, base_url: Optional[str] = None) -> str:
    """Fetch OHLCV time series from info service. Returns the same string format as vendor get_ticker_data."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    params = {"start_date": start_date, "end_date": end_date}
    try:
        data = _get(None, base_url, f"/api/data/ticker-data/{ticker.upper()}", params=params)
    except Exception as e:
        bad = _bad_parameter_message(e)
        if bad is not None:
            return bad
        raise
    if isinstance(data, dict) and "data" in data:
        return data["data"]
    return str(data)


_DEFAULT_FUNDAMENTALS_TIMEOUT_SECONDS = 90
_fundamentals_timeout: ContextVar[Optional[float]] = ContextVar("fundamentals_timeout", default=None)


@contextmanager
def fundamentals_timeout(seconds: float):
    """Use a shorter fundamentals timeout for calls made inside this block.

    Valuation peer search fetches up to ~20 stocks in a row; at 90 s each a slow
    data service could hold a paid run for half an hour. Callers whose code
    (or test fakes) call get_fundamentals(ticker) with one argument still get
    the shorter timeout this way.
    """
    token = _fundamentals_timeout.set(seconds)
    try:
        yield
    finally:
        _fundamentals_timeout.reset(token)


def get_fundamentals(ticker: str, base_url: Optional[str] = None, timeout: Optional[float] = None) -> str:
    """Fetch fundamentals from info service. Returns JSON string.

    timeout: seconds; when not given, the fundamentals_timeout() block value
    is used, else 90 s.
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    if timeout is None:
        timeout = _fundamentals_timeout.get() or _DEFAULT_FUNDAMENTALS_TIMEOUT_SECONDS
    data = _get(None, base_url, f"/api/data/fundamentals/{ticker.upper()}", timeout=timeout)
    if isinstance(data, dict):
        return json.dumps(data)
    return data


def get_company_info(ticker: str, base_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch company info from info service."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    try:
        return _get(None, base_url, f"/api/data/company/{ticker.upper()}")
    except Exception:
        return None


def get_extended_info(ticker: str, base_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch extended metrics (beta, market cap, margins, PE) from info service."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    try:
        return _get(None, base_url, f"/api/data/extended-info/{ticker.upper()}")
    except Exception:
        return None


class AnalystDataUnavailable(RuntimeError):
    """The data service could not be reached or answered 5xx for analyst recommendations."""


def get_analyst_recommendations(
    ticker: str,
    base_url: Optional[str] = None,
    raise_on_outage: bool = False,
) -> Optional[Dict[str, Any]]:
    """Fetch analyst recommendations from info service.

    Returns None on any error by default. With raise_on_outage=True, a timeout,
    connection error or HTTP 5xx (the backend's 503 for a Yahoo outage, T-264)
    raises AnalystDataUnavailable, so the caller does not read an outage as
    "no analyst coverage" (404 still returns None).
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    try:
        return _get(None, base_url, f"/api/data/analyst-recommendations/{ticker.upper()}")
    except Exception as exc:
        if raise_on_outage and _is_outage(exc):
            raise AnalystDataUnavailable(f"analyst recommendations for {ticker.upper()}: {exc}") from exc
        return None


class StatementsUnavailable(RuntimeError):
    """The data service could not be reached or answered 5xx for financial statements."""


def _bad_parameter_message(exc: Exception) -> Optional[str]:
    """A plain "bad parameter: <detail>" for the model when the backend answered 422.

    The market-data routes answer 422 for a malformed date or unknown indicator (T-392);
    the model needs the detail to fix its call, not an outage notice or a stack trace.
    """
    if requests is None or not isinstance(exc, requests.HTTPError):
        return None
    resp = getattr(exc, "response", None)
    if resp is None or getattr(resp, "status_code", None) != 422:
        return None
    detail: Any = None
    try:
        detail = resp.json().get("detail")
    except Exception:
        detail = None
    if not detail:
        detail = getattr(resp, "text", "") or "invalid request"
    return f"bad parameter: {detail}"


def _is_outage(exc: Exception) -> bool:
    # The backend answers 503 when Yahoo is down (T-211) so an outage is not read as
    # "this company has no financials"; timeouts and refused connections mean the same.
    if requests is None:
        return False
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, requests.HTTPError):
        status = getattr(exc.response, "status_code", None)
        return status is not None and status >= 500
    return False


def get_financial_statements(
    ticker: str,
    statement_type: str = "all",
    freq: str = "quarterly",
    base_url: Optional[str] = None,
    raise_on_outage: bool = False,
) -> Optional[Dict[str, Any]]:
    """Fetch financial statements (balance_sheet, cashflow, income_statement) from info service.

    Returns None on any error by default. With raise_on_outage=True, a timeout,
    connection error or HTTP 5xx raises StatementsUnavailable instead, so the
    caller can tell an outage apart from real "no data" (404 still returns None).
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    try:
        return _get(
            None,
            base_url,
            f"/api/data/financial-statements/{ticker.upper()}",
            params={"statement_type": statement_type, "freq": freq},
        )
    except Exception as exc:
        if raise_on_outage and _is_outage(exc):
            raise StatementsUnavailable(f"financial statements for {ticker.upper()}: {exc}") from exc
        return None


def get_financial_charts(
    ticker: str,
    freq: str = "annual",
    base_url: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch chart-ready financial time series (Revenue, EPS, Debt, FCF, etc.) from info service."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    try:
        return _get(
            None,
            base_url,
            f"/api/data/financial-charts/{ticker.upper()}",
            params={"freq": freq},
        )
    except Exception:
        return None


def get_events(
    ticker: str,
    lookback_days: int = 10,
    base_url: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch deterministic ticker events from /api/data/events/{ticker}."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    try:
        data = _get(
            None,
            base_url,
            f"/api/data/events/{ticker.upper()}",
            params={"lookback_days": lookback_days},
        )
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def get_edgar_filing_content(
    ticker: str,
    form: Optional[str] = None,
    limit: int = 1,
    base_url: Optional[str] = None,
) -> str:
    """Fetch extracted SEC EDGAR sections (risk factors, MD&A, competition) from info service. Returns formatted string for analyst."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    params: Dict[str, Any] = {"limit": limit}
    if form:
        params["form"] = form
    try:
        # Backend fetches SEC docs + runs LLM extraction; can exceed 30s for large 10-Ks (e.g. GOOG)
        data = _get(None, base_url, f"/api/data/edgar-filing-content/{ticker.upper()}", params=params, timeout=120)
    except Exception as e:
        return f"Unable to load SEC filing content for {ticker.upper()}: {e}"
    if not isinstance(data, dict):
        return f"No EDGAR filing content available for {ticker.upper()}."
    if data.get("error"):
        return f"No EDGAR filing content available for {ticker.upper()}. {data['error']}"
    filings = data.get("filings") or []
    if not filings:
        # A real "no filing of this form". A sec.gov outage now comes back as a 503
        # (T-284), which _get raises and the except above reports as a failure.
        return f"No EDGAR filing content available for {ticker.upper()}."
    # The backend sets extraction_error when the LLM section extraction failed (T-202),
    # and download_error when the filing document could not be fetched from sec.gov
    # (T-284). Sections are then empty, and writing "(none extracted)" would tell the
    # analyst the filing has no risk factors or MD&A, which is not true.
    failed = [f for f in filings if f.get("extraction_error") or f.get("download_error")]
    if len(failed) == len(filings):
        # "Underlying error:" is one of resource_extraction._ERROR_MARKERS; the
        # "Unable to load" prefix alone is not matched there, and without the marker
        # this message would be cited as an SEC source.
        first = failed[0]
        reason = (
            "sections could not be extracted from any filing"
            if first.get("extraction_error")
            else "the filings could not be loaded right now"
        )
        return (
            f"Unable to load SEC filing content for {ticker.upper()}: {reason} (temporary failure). "
            f"Underlying error: {first.get('extraction_error') or first.get('download_error')}"
        )
    parts = []
    for f in filings:
        form_type = f.get("form", "")
        filing_date = f.get("filing_date", "")
        if f.get("download_error"):
            parts.append(
                f"## {form_type} filed {filing_date}: This filing could not be loaded right now (temporary); "
                "do NOT conclude the disclosures (risk factors, MD&A, competition) are absent. "
                "Say the filing was unavailable."
            )
            continue
        if f.get("extraction_error"):
            # The analyst prompt only warns "don't conclude absent" for foreign filings,
            # but this failure hits US 10-Ks too, so the line carries the warning itself.
            parts.append(
                f"## {form_type} filed {filing_date}: Section extraction failed for this filing (temporary); "
                "do NOT conclude the disclosures (risk factors, MD&A, competition) are absent. "
                "Use read_sec_section / grep_sec_filing if available, or say the filing was unavailable."
            )
            continue
        sections = f.get("sections") or {}
        parts.append(f"## {form_type} filed {filing_date}")
        parts.append("\n### Risk Factors\n" + (sections.get("risk_factors") or "(none extracted)"))
        parts.append("\n### Management Discussion and Analysis\n" + (sections.get("management_mda") or "(none extracted)"))
        parts.append("\n### Competition\n" + (sections.get("competition") or "(none extracted)"))
        if sections.get("business_overview"):
            parts.append("\n### Business Overview\n" + sections["business_overview"])
        if sections.get("legal_proceedings"):
            parts.append("\n### Legal Proceedings\n" + sections["legal_proceedings"])
        if sections.get("market_risk_disclosures"):
            parts.append("\n### Market Risk Disclosures\n" + sections["market_risk_disclosures"])
    return "\n".join(parts)

def get_edgar_full_text(
    ticker: str,
    form: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Get complete SEC filing text for exploration (calls existing endpoint with raw=true).
    
    Returns:
        {
            "ticker": str,
            "filing": {"form": str, "filing_date": str, "accession_number": str},
            "text": str,
            "char_count": int,
            "error": str | None
        }
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    
    params: Dict[str, Any] = {"limit": 1, "raw": "true"}  # Use existing endpoint with raw=true
    if form:
        params["form"] = form
    
    try:
        data = _get(
            None,
            base_url,
            f"/api/data/edgar-filing-content/{ticker.upper()}",
            params=params,
            timeout=60,
        )
    except Exception as e:
        return {
            "ticker": ticker,
            "filing": None,
            "text": "",
            "char_count": 0,
            "error": str(e),
        }
    
    if isinstance(data, dict) and data.get("filings"):
        filing = data["filings"][0]
        if filing.get("download_error"):
            # Its empty text is a failed download (T-284), not an empty filing.
            return {
                "ticker": ticker,
                "filing": None,
                "text": "",
                "char_count": 0,
                "error": f"SEC filing could not be loaded right now: {filing['download_error']}",
            }
        return {
            "ticker": ticker,
            "filing": {
                "form": filing.get("form"),
                "filing_date": filing.get("filing_date"),
                "accession_number": filing.get("accession_number"),
            },
            "text": filing.get("text", ""),
            "char_count": filing.get("char_count", 0),
            "error": None,
        }
    
    return {
        "ticker": ticker,
        "filing": None,
        "text": "",
        "char_count": 0,
        # The backend answers {"filings": [], "error": None} when SEC.gov fails
        # or the ticker has no filing of this form; a None error here would let
        # callers treat an empty text as a real (empty) filing.
        "error": (data.get("error") if isinstance(data, dict) else None)
        or f"No {form or 'SEC'} filing available",
    }



def get_market_movers(count: int = 8, base_url: Optional[str] = None) -> Dict[str, Any]:
    """Fetch daily top gainers and losers (US market) from info service.
    Returns dict with 'gainers' and 'losers' lists of quote-like dicts."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    data = _get(None, base_url, "/api/data/market-movers", params={"count": count})
    if isinstance(data, dict):
        return data
    return {"gainers": [], "losers": []}


class ReportsUnavailable(RuntimeError):
    """The reports API could not be read (no login, 5xx, network error)."""


def _reports_headers() -> Dict[str, str]:
    # /api/data/reports needs a signed-in user. Outside the backend the chat agent has
    # no session, so without the user's API key every call got 401 and was read as
    # "no reports exist" (same fix as portfolio_deep_research/tools.py).
    key = os.environ.get("FLOWDECK_API_KEY", "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


def _reports_error(exc: Exception) -> ReportsUnavailable:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    # Never echo the exception text: a proxy could put the Authorization header in it.
    detail = f"HTTP {status}" if status is not None else type(exc).__name__
    return ReportsUnavailable(f"reports API error ({detail})")


def _status(exc: Exception) -> Optional[int]:
    return getattr(getattr(exc, "response", None), "status_code", None)


def _is_not_found(exc: Exception) -> bool:
    return _status(exc) == 404


def get_reports(
    ticker: str,
    date: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch reports for a ticker from /api/data/reports/{ticker}. Auth required.

    Returns dict with report_run_id, report_date, reports; None when not configured or
    the backend answered 404 (no run for that date) or 400 (the date is neither
    YYYY-MM-DD nor a run id, e.g. a model passing "last week"). That 400 is the same
    "no report for that date" answer the in-process path gives, so the caller can list
    the available dates instead of blaming FLOWDECK_API_KEY. Any other failure (401/403 without
    FLOWDECK_API_KEY, 5xx, network) raises ReportsUnavailable, so callers do not tell
    the user that no reports exist when they simply could not be read.
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    params: Dict[str, str] = {}
    if date:
        params["date"] = date
    path = f"/api/data/reports/{ticker.upper()}"
    try:
        data = _get(None, base_url, path, params=params if params else None, headers=_reports_headers())
    except Exception as exc:
        if _is_not_found(exc) or _status(exc) == 400:
            return None
        raise _reports_error(exc) from None
    if not isinstance(data, dict):
        raise ReportsUnavailable("reports API returned a non-JSON answer")
    return data


def get_report_dates(ticker: str, base_url: Optional[str] = None) -> List[str]:
    """List report dates for a ticker from /api/data/reports/{ticker}/dates.

    Auth required. Returns list of date strings (newest first); raises
    ReportsUnavailable on any error other than 404 (see get_reports).
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return []
    try:
        data = _get(None, base_url, f"/api/data/reports/{ticker.upper()}/dates", headers=_reports_headers())
    except Exception as exc:
        if _is_not_found(exc):
            return []
        raise _reports_error(exc) from None
    if isinstance(data, dict) and "dates" in data:
        return data["dates"] or []
    return []


def is_configured() -> bool:
    """Return True if info service URL is set."""
    return _get_info_service_base_url() is not None


def require_info_service() -> None:
    """Raise if INFO_SERVICE_URL is not set. Call at tool/graph init for fail-fast."""
    if _get_info_service_base_url() is None:
        raise ValueError(
            "INFO_SERVICE_URL (or config info_service_url) must be set. "
            "Agents work only with the backend."
        )


INDICATORS_UNAVAILABLE_TEXT = (
    "Technical indicators could not be loaded right now (the market data provider is "
    "unavailable). Do not infer or estimate indicator values; say they are unavailable."
)


class IndicatorsUnavailable(RuntimeError):
    """The data service could not be reached or answered 5xx for technical indicators."""


def get_indicators(
    ticker: str,
    indicator: str,
    curr_date: str,
    look_back_days: int = 30,
    base_url: Optional[str] = None,
) -> str:
    """Fetch technical indicators from info service. Returns formatted string."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    params = {"indicator": indicator, "curr_date": curr_date, "look_back_days": look_back_days}
    try:
        data = _get(None, base_url, f"/api/data/indicators/{ticker.upper()}", params=params, timeout=90)
    except Exception as e:
        # The backend answers 503 when no prices could be loaded (T-281); before, it sent a
        # table of blank values and the analyst wrote about RSI/MACD it never saw.
        if _is_outage(e):
            raise IndicatorsUnavailable(INDICATORS_UNAVAILABLE_TEXT) from e
        bad = _bad_parameter_message(e)
        if bad is not None:
            return bad
        raise
    if isinstance(data, dict) and "data" in data:
        return data["data"]
    return str(data)


def get_global_news(
    curr_date: str,
    lookback_days: int = 7,
    limit: int = 10,
    query: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Fetch global/macro news from info service. Returns formatted string."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    params: Dict[str, Any] = {"curr_date": curr_date, "lookback_days": lookback_days, "limit": limit}
    if query:
        params["query"] = query
    data = _get(None, base_url, "/api/data/global-news", params=params, timeout=90)
    if isinstance(data, dict) and "data" in data:
        return data["data"]
    return str(data)


def get_insider_sentiment(
    ticker: str,
    curr_date: str,
    base_url: Optional[str] = None,
) -> str:
    """Fetch insider sentiment from info service. Returns formatted string."""
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        raise ValueError("Info service URL not configured (set INFO_SERVICE_URL or config info_service_url)")
    params = {"curr_date": curr_date}
    data = _get(None, base_url, f"/api/data/insider-sentiment/{ticker.upper()}", params=params)
    if isinstance(data, dict) and "data" in data:
        return data["data"]
    return str(data)


def get_polymarket_sentiment(
    ticker: str,
    base_url: Optional[str] = None,
    *,
    top_n: Optional[int] = None,
    max_markets: Optional[int] = None,
    timeout: int = 90,
) -> Optional[Dict[str, Any]]:
    """
    Fetch Polymarket prediction markets related to a ticker from info service.

    Calls GET /api/polymarket/ticker/{ticker}. Returns the dict:
        {
            "ticker": str,
            "overall_sentiment": None,    # no longer inferred: event odds give no stock direction
            "confidence": None,
            "trend": "unknown",
            "narratives": dict,
            "top_markets": list[dict],    # question, probability, change_24h (either may be None), volume, url, ...
            "market_count": int,
            "last_updated": str,
            "error": str | None,
        }
    Returns None if the service is not configured or the request fails.

    top_n / max_markets are passed through as query params when set (the
    server caps them); None keeps the server defaults.
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    params: Dict[str, Any] = {}
    if top_n is not None:
        params["top_n"] = top_n
    if max_markets is not None:
        params["max_markets"] = max_markets
    try:
        data = _get(
            None,
            base_url,
            f"/api/polymarket/ticker/{ticker.upper()}",
            params=params or None,
            timeout=timeout,
        )
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def get_market_rates(base_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Fetch current market rates (treasury yields, risk-free rate) from info service.
    
    Returns:
        Dictionary with market rates. Any rate that could not be fetched is None:
        {
            "risk_free_rate": float | None,  # 10-year treasury (standard for WACC)
            "treasury_10y": float | None,
            "treasury_2y": float | None,
            "treasury_3m": float | None,
            "vix": float | None,
            "market_risk_premium": float | None,
            "last_updated": str (ISO format),
            "source": "FRED" | "partial" | "unavailable",
            "field_sources": {field: str | None},
            "cache_age_hours": float
        }

        Returns None if the service is not configured or any error occurs
        (including a timeout).
    """
    base_url = base_url or _get_info_service_base_url()
    if not base_url:
        return None
    try:
        return _get(None, base_url, "/api/data/market-rates")
    except Exception:
        return None
