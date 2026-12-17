import logging
import os
from typing import Annotated, Optional

from log_redaction import redact_secrets

# Import from vendor-specific modules
from .reddit_utils import get_reddit_global_news_online
from .yfinance_quotes import get_YFin_data_online, get_stock_stats_indicators_window
from .google import get_global_news_google
from .openai import get_global_news_openai
from .serpapi_news import get_global_news_serpapi
from .yahoo_news import get_global_news_yahoo
from .alpha_vantage import (
    get_stock as get_alpha_vantage_stock,
    get_indicator as get_alpha_vantage_indicator,
)
from .alpha_vantage_common import AlphaVantageRateLimitError
from .quote import QuoteProviderUnavailable

# Configuration and routing logic
from .config import get_config

logger = logging.getLogger(__name__)


class NewsProviderUnavailable(QuoteProviderUnavailable, RuntimeError):
    """Every global-news source failed (T-308). Before, the plain RuntimeError below reached
    /api/data/global-news as a bare 500, while the other market-data routes answer a
    retryable 503. Still a RuntimeError so existing direct callers that catch that keep working."""

METHOD_ALIASES = {
    # Backward compatibility after stock->ticker rename.
    "get_stock_data": "get_ticker_data",
}

# Tools organized by category
TOOLS_CATEGORIES = {
    "core_stock_apis": {
        "description": "OHLCV stock price data",
        "tools": [
            "get_ticker_data"
        ]
    },
    "technical_indicators": {
        "description": "Technical analysis indicators",
        "tools": [
            "get_indicators"
        ]
    },
    "news_data": {
        "description": "News (public/insiders, original/processed)",
        "tools": [
            "get_global_news",
            "get_insider_sentiment",
        ]
    }
}

VENDOR_LIST = [
    "yfinance",
    "openai",
    "google",
]

# Mapping of methods to their vendor-specific implementations
VENDOR_METHODS = {
    # core_stock_apis
    "get_ticker_data": {
        "alpha_vantage": get_alpha_vantage_stock,
        "yfinance": get_YFin_data_online,
    },
    # technical_indicators
    "get_indicators": {
        "alpha_vantage": get_alpha_vantage_indicator,
        "yfinance": get_stock_stats_indicators_window,
    },
    # news_data. Company fundamentals, statements, news and insider transactions are not
    # routed here: they go through market.py (*_app_format, get_fundamentals_core,
    # get_financial_statements) and the data gateway (T-277).
    "get_global_news": {
        "yfinance": get_global_news_yahoo,
        "serpapi": get_global_news_serpapi,
        "openai": get_global_news_openai,
        "google": get_global_news_google,
        "reddit_online": get_reddit_global_news_online,
    },
    # No data source exists for insider sentiment; the HTTP endpoint answers 503
    # before reaching here, so an empty map only makes direct callers fail loudly.
    "get_insider_sentiment": {},
}

def get_category_for_method(method: str) -> str:
    """Get the category that contains the specified method."""
    method = METHOD_ALIASES.get(method, method)
    for category, info in TOOLS_CATEGORIES.items():
        if method in info["tools"]:
            return category
    raise ValueError(f"Method '{method}' not found in any category")

def _backend_supports_openai_responses_api() -> bool:
    """Check if the configured backend supports OpenAI's Responses API.
    
    The Responses API (client.responses.create()) is only available on
    OpenAI's official API endpoint. Other backends (Azure, Ollama, Anthropic, etc.)
    do not support this API.
    """
    config = get_config()
    backend_url = config.get("backend_url", "")
    
    # Only OpenAI's official API supports the Responses API
    return backend_url == "https://api.openai.com/v1"

def get_vendor(category: str, method: str = None) -> str:
    """Get the configured vendor for a data category or specific tool method.
    Tool-level configuration takes precedence over category-level.
    """
    config = get_config()

    # Check tool-level configuration first (if method provided)
    if method:
        method = METHOD_ALIASES.get(method, method)
        tool_vendors = config.get("tool_vendors", {})
        if method in tool_vendors:
            return tool_vendors[method]

    # Fall back to category-level configuration
    return config.get("data_vendors", {}).get(category, "yfinance")

def _redact_vendor_error(e: Exception) -> str:
    return redact_secrets(
        f"{type(e).__name__}: {e}",
        os.getenv("ALPHA_VANTAGE_API_KEY", ""),
    )


def _route(method: str, *args, **kwargs):
    """Internal: route to configured vendor with fallback. Not part of the public API."""
    method = METHOD_ALIASES.get(method, method)
    category = get_category_for_method(method)
    vendor_config = get_vendor(category, method)

    # Handle comma-separated vendors
    primary_vendors = [v.strip() for v in vendor_config.split(',')]

    if method not in VENDOR_METHODS:
        raise ValueError(f"Method '{method}' not supported")

    # Get all available vendors for this method for fallback
    all_available_vendors = list(VENDOR_METHODS[method].keys())
    
    # Filter out "openai" vendor if backend doesn't support OpenAI Responses API
    # The OpenAI dataflow functions use responses.create() which is only available
    # on OpenAI's official API endpoint
    if not _backend_supports_openai_responses_api():
        if "openai" in all_available_vendors:
            all_available_vendors.remove("openai")
            logger.info("Skipping 'openai' vendor for %s - backend does not support OpenAI Responses API", method)
        if "openai" in primary_vendors:
            primary_vendors.remove("openai")
            logger.info("Removing 'openai' from primary vendors for %s - backend does not support OpenAI Responses API", method)
    
    # Create fallback vendor list: primary vendors first, then remaining vendors as fallbacks
    fallback_vendors = primary_vendors.copy()
    for vendor in all_available_vendors:
        if vendor not in fallback_vendors:
            fallback_vendors.append(vendor)

    # Debug: log fallback ordering
    primary_str = " → ".join(primary_vendors)
    fallback_str = " → ".join(fallback_vendors)
    logger.debug("%s - Primary: [%s] | Full fallback order: [%s]", method, primary_str, fallback_str)

    # Track results and execution state
    results = []
    vendor_attempt_count = 0
    any_primary_vendor_attempted = False
    successful_vendor = None
    vendor_errors = []  # Track errors for better error messages
    provider_unavailable = None  # first "provider down" error, re-raised if nothing else answers

    for vendor in fallback_vendors:
        if vendor not in VENDOR_METHODS[method]:
            if vendor in primary_vendors:
                logger.info("Vendor '%s' not supported for method '%s', falling back to next vendor", vendor, method)
            continue
        # Without a key every Alpha Vantage call fails, and get_indicator turns that into an
        # "Error retrieving ..." string that would be cached as the answer (T-281).
        if vendor == "alpha_vantage" and not os.getenv("ALPHA_VANTAGE_API_KEY", "").strip():
            logger.debug("Skipping 'alpha_vantage' for %s: ALPHA_VANTAGE_API_KEY not set", method)
            continue

        vendor_impl = VENDOR_METHODS[method][vendor]
        is_primary_vendor = vendor in primary_vendors
        vendor_attempt_count += 1

        # Track if we attempted any primary vendor
        if is_primary_vendor:
            any_primary_vendor_attempted = True

        # Debug: log current attempt
        vendor_type = "PRIMARY" if is_primary_vendor else "FALLBACK"
        logger.debug("Attempting %s vendor '%s' for %s (attempt #%s)", vendor_type, vendor, method, vendor_attempt_count)

        # Handle list of methods for a vendor
        if isinstance(vendor_impl, list):
            vendor_methods = [(impl, vendor) for impl in vendor_impl]
            logger.debug("Vendor '%s' has multiple implementations: %s functions", vendor, len(vendor_methods))
        else:
            vendor_methods = [(vendor_impl, vendor)]

        # Run methods for this vendor
        vendor_results = []
        for impl_func, vendor_name in vendor_methods:
            try:
                logger.debug("Calling %s from vendor '%s'...", impl_func.__name__, vendor_name)
                result = impl_func(*args, **kwargs)
                vendor_results.append(result)
                logger.info("%s from vendor '%s' completed successfully", impl_func.__name__, vendor_name)

            except AlphaVantageRateLimitError as e:
                if vendor == "alpha_vantage":
                    logger.warning("Alpha Vantage rate limit exceeded, falling back to next available vendor")
                    logger.debug("Rate limit details: %s", _redact_vendor_error(e))
                vendor_errors.append(f"{vendor_name}: {_redact_vendor_error(e)}")
                # Continue to next vendor for fallback
                continue
            except Exception as e:
                if isinstance(e, QuoteProviderUnavailable) and provider_unavailable is None:
                    provider_unavailable = e
                # Log error but continue with other implementations
                # Vendor errors can carry the request URL with its API key (requests'
                # HTTPError / ConnectionError text); this text is logged and becomes the
                # RuntimeError below, which a 500 logs again (T-527).
                detail = _redact_vendor_error(e)
                error_msg = f"{impl_func.__name__} from vendor '{vendor_name}' failed: {detail}"
                logger.warning("FAILED: %s", error_msg)
                vendor_errors.append(f"{vendor_name}: {detail}")
                continue

        # Add this vendor's results
        if vendor_results:
            # For global news, treat an empty/whitespace string as no result and try next vendor
            if method == "get_global_news" and len(vendor_results) == 1:
                single = vendor_results[0]
                if isinstance(single, str) and not single.strip():
                    logger.info(
                        "Vendor '%s' returned empty for %s, trying next vendor",
                        vendor,
                        method,
                    )
                    continue
            # Alpha Vantage's get_indicator answers every failure (bad key, empty response,
            # missing column) with an "Error ..." string instead of raising; that is not data.
            if method == "get_indicators" and len(vendor_results) == 1:
                single = vendor_results[0]
                if isinstance(single, str) and single.lstrip().startswith("Error"):
                    logger.warning("Vendor '%s' returned an error for %s: %s", vendor, method, single[:200])
                    vendor_errors.append(f"{vendor}: {single[:200]}")
                    continue
            results.extend(vendor_results)
            successful_vendor = vendor
            result_summary = f"Got {len(vendor_results)} result(s)"
            logger.info("Vendor '%s' succeeded - %s", vendor, result_summary)

            # Stopping logic: Stop after first successful vendor for single-vendor configs
            # Multiple vendor configs (comma-separated) may want to collect from multiple sources
            if len(primary_vendors) == 1:
                logger.debug("Stopping after successful vendor '%s' (single-vendor config)", vendor)
                break
        else:
            logger.warning("Vendor '%s' produced no results", vendor)

    # Final result summary
    if not results:
        logger.error("FAILURE: All %s vendor attempts failed for method '%s'", vendor_attempt_count, method)
        # Yahoo down with no other vendor answering (e.g. no Alpha Vantage key) must reach the
        # routers as the provider-down error so they answer a retryable 503, not a 500 (T-272).
        if provider_unavailable is not None:
            raise provider_unavailable
        # Propagate failure so the data cache never stores an outage as news.
        # Only global news gets the provider-down type: its sources raise ValueError /
        # RuntimeError / YahooNewsError on an outage, and turning every all-failed method into
        # a 503 would hide real bugs elsewhere as "try again".
        error_details = "\n".join(f"  - {err}" for err in vendor_errors) if vendor_errors else "  (No detailed error information available)"
        error_message = (
            f"All vendor implementations failed for method '{method}'. "
            f"Attempted {vendor_attempt_count} vendor(s).\n"
            f"Errors:\n{error_details}"
        )
        if method == "get_global_news":
            raise NewsProviderUnavailable(error_message)
        raise RuntimeError(error_message)
    else:
        logger.info("Method '%s' completed with %s result(s) from %s vendor attempt(s)", method, len(results), vendor_attempt_count)

    # Return single result if only one, otherwise concatenate as string
    if len(results) == 1:
        return results[0]
    else:
        # Convert all results to strings and concatenate
        return '\n'.join(str(result) for result in results)


# --- Public domain API: callers use these, not _route ---

def get_ticker_data(ticker: str, start_date: str, end_date: str) -> str:
    """OHLCV time series for a ticker. Vendor selection and fallback are internal."""
    return _route("get_ticker_data", ticker.upper(), start_date, end_date)


def get_indicators(
    ticker: str,
    indicator: str,
    curr_date: str,
    look_back_days: int = 30,
) -> str:
    """Technical indicators (RSI, MACD, etc.). Vendor selection and fallback are internal."""
    return _route("get_indicators", ticker.upper(), indicator, curr_date, look_back_days)


def get_global_news(
    curr_date: str,
    lookback_days: int = 7,
    limit: int = 10,
    query: Optional[str] = None,
) -> str:
    """Global/macro news. Vendor selection and fallback are internal."""
    return _route("get_global_news", curr_date, lookback_days, limit, query=query)


def get_insider_sentiment(ticker: str, curr_date: str) -> str:
    """Insider sentiment for a ticker. Vendor selection and fallback are internal."""
    return _route("get_insider_sentiment", ticker.upper(), curr_date)
