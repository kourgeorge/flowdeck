"""
Polymarket API Client

This module provides functions to interact with the Polymarket prediction market API.
It handles fetching markets, prices, and historical data with caching and error handling.

API Documentation: https://docs.polymarket.com/
"""

import json
import os
import time
import logging
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime, timedelta, timezone
import requests
from ai_engine.processing.numbers import to_finite_float
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

# API Configuration
POLYMARKET_API_BASE_URL = os.getenv(
    "POLYMARKET_API_BASE_URL",
    "https://gamma-api.polymarket.com"
)
POLYMARKET_CLOB_API_URL = os.getenv(
    "POLYMARKET_CLOB_API_URL", 
    "https://clob.polymarket.com"
)

# Cache configuration
CACHE_TTL_PRICES = int(os.getenv("POLYMARKET_CACHE_TTL", "300"))  # 5 minutes
CACHE_TTL_MARKETS = 3600  # 1 hour for market lists

# Filtering thresholds - lowered to capture more markets
# These can be overridden via environment variables
MIN_VOLUME = int(os.getenv("POLYMARKET_MIN_VOLUME", "10"))  # Lowered from 100 to 10
MIN_LIQUIDITY = int(os.getenv("POLYMARKET_MIN_LIQUIDITY", "10"))  # Lowered from 50 to 10

# Request timeout. 10 s, not 30: a Polymarket that accepts the connection but
# never answers used to hold a keyword search for 4 x 30 s plus backoff (T-229).
REQUEST_TIMEOUT = 10


class PolymarketAPIError(Exception):
    """Base exception for Polymarket API errors.

    `status_code` is Polymarket's HTTP status when the error came from one,
    else None; search_markets_by_keywords uses it to tell our own bad query
    (400) from Polymarket failing (T-315).
    """

    status_code: Optional[int] = None


class PolymarketUnavailableError(PolymarketAPIError):
    """API temporarily unavailable."""
    pass


class PolymarketRateLimitError(PolymarketUnavailableError):
    """Rate limit exceeded.

    A subclass of PolymarketUnavailableError because, to our users, a 429 is
    the same as an outage: we can't get the data right now, and that is not
    "no relevant markets" (T-227). `retry_after` is Polymarket's own
    Retry-After in seconds, or None when it didn't send a usable one.
    """

    def __init__(self, message: str, retry_after: Optional[int] = None):
        super().__init__(message)
        self.retry_after = retry_after


def _parse_retry_after(value: Optional[str]) -> Optional[int]:
    # Only the delay-seconds form; an HTTP-date or junk value means "unknown"
    # rather than a guessed number.
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def _get_session() -> requests.Session:
    """
    Create a requests session with retry logic.
    
    Returns:
        Configured requests.Session with exponential backoff
    """
    session = requests.Session()
    
    # raise_on_status=False: once retries run out, hand back the last 429/5xx
    # answer instead of raising RetryError, so _make_request sees the status
    # and Polymarket's own Retry-After (T-227); urllib3's RetryError keeps
    # neither. respect_retry_after_header=False: otherwise urllib3 sleeps out
    # a 429's Retry-After before every retry, so a "Retry-After: 120" would
    # hold one keyword search for ~6 minutes, and we search up to 15.
    # read=False: a read timeout is not retried (T-229). A Polymarket that
    # hangs would otherwise cost 4 full timeouts per request; connect errors
    # and 429/5xx answers are still retried.
    retry_strategy = Retry(
        total=3,
        read=False,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
        respect_retry_after_header=False,
    )
    
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    
    return session


def _make_request(
    url: str,
    params: Optional[Dict] = None,
    timeout: Optional[float] = None
) -> Dict:
    """
    Make HTTP request with error handling.
    
    Args:
        url: Full URL to request
        params: Query parameters
        timeout: Request timeout in seconds; None means REQUEST_TIMEOUT, read
            at call time so it can be changed without re-importing

    Returns:
        JSON response as dictionary
        
    Raises:
        PolymarketAPIError: On API errors
        PolymarketRateLimitError: On rate limit
        PolymarketUnavailableError: On timeout/unavailable
    """
    session = _get_session()
    if timeout is None:
        timeout = REQUEST_TIMEOUT

    try:
        response = session.get(url, params=params, timeout=timeout)
        
        # Handle rate limiting
        if response.status_code == 429:
            retry_after = _parse_retry_after(response.headers.get('Retry-After'))
            logger.warning(f"Polymarket rate limit hit, retry after {retry_after}s")
            raise PolymarketRateLimitError(
                f"Rate limit exceeded, retry after {retry_after}s", retry_after=retry_after
            )

        # A 502/503 is Polymarket's usual outage answer; treating it as a plain
        # API error made every caller report "no relevant markets" (T-227).
        if response.status_code >= 500:
            logger.error(f"Polymarket API server error {response.status_code}: {url}")
            raise PolymarketUnavailableError(f"Polymarket answered HTTP {response.status_code}")

        # A 403 means Polymarket (or its CDN) is blocking us: no request will
        # work until that lifts, so it is an outage, not "no markets" (T-315).
        if response.status_code == 403:
            logger.error(f"Polymarket API refused the request (403): {url}")
            raise PolymarketUnavailableError("Polymarket answered HTTP 403")

        response.raise_for_status()
        try:
            return response.json()
        except ValueError:
            # A 200 with an HTML error/challenge page instead of JSON is an
            # outage too; requests' JSONDecodeError is a ValueError (T-315).
            logger.error(f"Polymarket API answered 200 without JSON: {url}")
            raise PolymarketUnavailableError("Polymarket answered with a non-JSON page")

    except PolymarketAPIError:
        # Raised above on purpose; the catch-all below would re-wrap it as a
        # plain PolymarketAPIError and hide the outage.
        raise

    except requests.exceptions.RetryError as e:
        # Backup for a session built without raise_on_status=False: its Retry
        # gives up on repeated 429/5xx answers with this error (no status or
        # Retry-After kept), and it is an outage too.
        logger.error(f"Polymarket API kept failing after retries: {e}")
        raise PolymarketUnavailableError("Polymarket API kept failing after retries")

    except requests.exceptions.Timeout:
        logger.error(f"Polymarket API timeout: {url}")
        raise PolymarketUnavailableError("API request timeout")
        
    except requests.exceptions.ConnectionError as e:
        logger.error(f"Polymarket API connection error: {e}")
        raise PolymarketUnavailableError("Cannot connect to Polymarket API")
        
    except requests.exceptions.HTTPError as e:
        logger.error(f"Polymarket API HTTP error: {e}")
        error = PolymarketAPIError(f"HTTP error: {e}")
        error.status_code = getattr(e.response, "status_code", None)
        raise error
        
    except Exception as e:
        logger.error(f"Unexpected error calling Polymarket API: {e}")
        raise PolymarketAPIError(f"Unexpected error: {e}")


def _is_market_open(market: Dict) -> bool:
    """
    Return True if the market is currently open/unresolved.

    Checks the per-market active/closed/archived flags and, crucially,
    the end_date field — a market whose end_date is in the past is resolved
    even if the API still returns it with active=true in a keyword search.
    """
    # Explicit closed/archived flags take priority
    if market.get('closed') is True or market.get('archived') is True:
        return False
    if market.get('active') is False:
        return False

    # Check end_date: reject markets that ended before today
    from datetime import timezone as _tz
    now_naive = datetime.now(_tz.utc).replace(tzinfo=None)
    for key in ('endDate', 'end_date', 'end_date_iso', 'endDateIso'):
        raw = market.get(key)
        if not raw:
            continue
        try:
            # Strip trailing Z / timezone info for naive UTC comparison
            clean = str(raw).replace('Z', '').split('+')[0].strip()
            # Support "2025-07-01T00:00:00" and "2025-07-01" formats
            if 'T' in clean:
                end_dt = datetime.strptime(clean[:19], '%Y-%m-%dT%H:%M:%S')
            else:
                end_dt = datetime.strptime(clean[:10], '%Y-%m-%d')
            if end_dt < now_naive:
                return False
        except (ValueError, TypeError):
            pass  # Unparseable date — don't reject on that alone

    return True


def fetch_markets(
    query: Optional[str] = None,
    active: bool = True,
    limit: int = 100,
    offset: int = 0,
    tag_slug: Optional[str] = None,
    order: str = "startDate",
) -> List[Dict]:
    """
    Fetch markets from Polymarket API.

    Keyword searches go through /public-search (real full-text matching on
    q=); browse-without-query uses /events.  The /events title= param does
    NOT filter server-side — it silently returns the default event list — so
    it must never be used for keyword search.  Returns only open, unresolved
    markets by checking both server-side active/closed flags and per-market
    end_date so that old resolved markets never appear.

    Args:
        query: Search query string
        active: If True, only return active (unresolved) markets
        limit: Maximum number of markets to return
        offset: Pagination offset
        tag_slug: Gamma tag to restrict /events to (browse only, no query)
        order: Gamma event field to sort /events by, newest-first by default

    Returns:
        List of market dictionaries extracted from events

    Raises:
        PolymarketAPIError: On API errors
    """
    params: Dict[str, Any] = {}

    if query:
        # /public-search does case-insensitive full-text keyword matching and
        # returns events (each with a 'markets' array) under an 'events' key.
        url = f"{POLYMARKET_API_BASE_URL}/public-search"
        params["q"] = query
        params["limit_per_type"] = limit
        if active:
            params["events_status"] = "active"
    else:
        # No query → browse active events, newest first unless asked otherwise.
        url = f"{POLYMARKET_API_BASE_URL}/events"
        params["limit"] = limit
        params["offset"] = offset
        if tag_slug:
            params["tag_slug"] = tag_slug
        if active:
            params["active"] = "true"
            params["closed"] = "false"
            params["order"] = order
            params["ascending"] = "false"

    try:
        logger.info(f"Fetching Polymarket data: query={query}, url={url}")
        data = _make_request(url, params=params)

        # /public-search wraps events in {'events': [...]}, /events returns a
        # bare list or {'data': [...]}.
        if isinstance(data, list):
            events = data
        else:
            events = data.get('events') or data.get('data') or []
        logger.info(f"Found {len(events)} events for query '{query}'")
        
        # Extract markets from events and flatten
        all_markets = []
        for event in events:
            # Skip if event is not a dict
            if not isinstance(event, dict):
                logger.warning(f"Skipping non-dict event: {type(event)}")
                continue
                
            # Each event contains a 'markets' array
            event_markets = event.get('markets', [])
            if not isinstance(event_markets, list):
                logger.warning(f"Event markets is not a list: {type(event_markets)}")
                continue
                
            for idx, market in enumerate(event_markets):
                # Skip if market is not a dict
                if not isinstance(market, dict):
                    logger.warning(f"Skipping non-dict market: {type(market)}")
                    continue

                # Add event-level data to market for context
                market['event_title'] = event.get('title', '')
                market['event_slug'] = event.get('slug', '')
                market['event_description'] = event.get('description', '')
                # Use event end date as fallback for per-market end date
                for date_key in ('endDate', 'end_date'):
                    if not market.get(date_key) and event.get(date_key):
                        market[date_key] = event[date_key]
                # Use event volume if market volume not available
                if not market.get('volume'):
                    market['volume'] = event.get('volume', 0)
                if not market.get('liquidity'):
                    market['liquidity'] = event.get('liquidity', 0)

                # Skip resolved/closed markets — check per-market flags and end_date
                if active and not _is_market_open(market):
                    continue

                # Debug: Log first accepted market structure
                if idx == 0 and len(all_markets) == 0:
                    logger.info(f"Sample market keys: {list(market.keys())}")

                all_markets.append(market)
        
        # Filter by volume and liquidity thresholds
        filtered_markets = []
        filtered_count = 0
        for market in all_markets:
            try:
                volume = float(market.get('volume', 0)) if market.get('volume') else 0
                liquidity = float(market.get('liquidity', 0)) if market.get('liquidity') else 0
                if volume >= MIN_VOLUME and liquidity >= MIN_LIQUIDITY:
                    filtered_markets.append(market)
                else:
                    filtered_count += 1
                    if filtered_count <= 3:  # Log first 3 filtered markets for debugging
                        logger.info(
                            f"Filtered market '{market.get('question', market.get('event_title', 'N/A'))[:50]}...': "
                            f"volume={volume:.2f} (min={MIN_VOLUME}), "
                            f"liquidity={liquidity:.2f} (min={MIN_LIQUIDITY})"
                        )
            except (ValueError, TypeError) as e:
                logger.warning(f"Invalid volume/liquidity data for market {market.get('id')}: {e}")
                continue
        
        logger.info(f"Fetched {len(filtered_markets)} markets from {len(events)} events (filtered from {len(all_markets)} total markets)")
        return filtered_markets
        
    except PolymarketAPIError:
        raise
    except Exception as e:
        logger.error(f"Error fetching markets: {e}")
        raise PolymarketAPIError(f"Failed to fetch markets: {e}")


def get_market_details(market_id: str) -> Dict:
    """
    Get detailed information about a specific market.
    
    Args:
        market_id: Market ID (Ethereum address)
        
    Returns:
        Market details dictionary with all available information
        
    Raises:
        PolymarketAPIError: On API errors
    """
    url = f"{POLYMARKET_API_BASE_URL}/markets/{market_id}"
    
    try:
        logger.info(f"Fetching market details: {market_id}")
        data = _make_request(url)
        return data
        
    except PolymarketAPIError:
        raise
    except Exception as e:
        logger.error(f"Error fetching market details: {e}")
        raise PolymarketAPIError(f"Failed to fetch market details: {e}")


def search_markets_by_keywords(
    keywords: List[str],
    active: bool = True,
    limit_per_keyword: int = 20,
) -> Tuple[List[Dict], Optional[PolymarketUnavailableError]]:
    """
    Search for markets matching any of the provided keywords.
    
    Args:
        keywords: List of search terms
        active: Only return active markets
        limit_per_keyword: Max results per keyword
        
    Returns:
        ``(markets, outage)``: the deduplicated markets, and the
        PolymarketUnavailableError that cut the search short, or None when
        every keyword was searched. Raises instead when the outage hit before
        any market was found, or when every keyword failed.
    """
    all_markets = []
    seen_ids = set()
    last_error: Optional[PolymarketAPIError] = None
    succeeded = 0

    # /public-search matching is case-insensitive, so a single query per keyword
    # is sufficient (no need to also search the uppercase variant).
    for keyword in keywords:
        try:
            markets = fetch_markets(
                query=keyword,
                active=active,
                limit=limit_per_keyword
            )
            succeeded += 1

            # Deduplicate by market ID
            for market in markets:
                market_id = market.get('id')
                if market_id and market_id not in seen_ids:
                    seen_ids.add(market_id)
                    # Add search keyword for relevance tracking
                    market['matched_keyword'] = keyword
                    all_markets.append(market)

        except PolymarketUnavailableError as e:
            # Stop at the first outage answer (T-229). Each keyword costs ~4
            # requests and ~6 s of session retries, so trying all 10 keywords
            # during an outage held a server thread for ~60 s and 40 requests,
            # long after the Daily Brief's 25 s wait gave up, and made a 429
            # worse. The next keyword would almost surely hit the same outage.
            if all_markets:
                logger.warning(
                    f"Polymarket unavailable at keyword '{keyword}' ({e}); "
                    f"returning {len(all_markets)} markets from earlier keywords"
                )
                # The caller must know these are only part of the results:
                # without the outage a single off-topic hit read as "no markets
                # met relevance threshold" instead of an outage (T-235).
                return all_markets, e
            raise

        except PolymarketAPIError as e:
            # A plain error (e.g. a 400 on one odd keyword) is about that
            # keyword only, so the others are still worth trying.
            logger.warning(f"Error searching for keyword '{keyword}': {e}")
            last_error = e
            continue

    # One bad keyword should not hide the others' results, but if every search
    # failed this is an outage, not "no relevant markets" (T-225). Returning []
    # here made callers tell users and the analyst there was simply nothing to show.
    # Raise it as an outage: callers only pass on PolymarketUnavailableError,
    # so a plain error here (e.g. a 403 or a broken page on every keyword)
    # still came out as "No relevant markets found" (T-315). A 400 on every
    # keyword is the exception: that is our query, not Polymarket being down.
    if last_error is not None and succeeded == 0:
        if isinstance(last_error, PolymarketUnavailableError) or last_error.status_code == 400:
            raise last_error
        raise PolymarketUnavailableError(
            f"Every Polymarket search failed: {last_error}"
        ) from last_error

    logger.info(f"Found {len(all_markets)} unique markets across {len(keywords)} keywords")
    return all_markets, None


def get_market_history(
    market_id: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    interval: str = "1d"
) -> List[Dict]:
    """
    Get the YES-outcome price history of a market.

    Gamma has no /markets/{id}/history route (it was assumed, never checked,
    and 404ed for every market). History lives on the CLOB as
    GET /prices-history, keyed by the outcome's CLOB token id, so we first
    read the market from Gamma to get its clobTokenIds (T-411).

    Args:
        market_id: Gamma market ID
        start_date: Start date in YYYY-MM-DD format, UTC (default: 30 days ago)
        end_date: End date in YYYY-MM-DD format, UTC, inclusive (default: today)
        interval: Point spacing ('1h', '1d', '1w'), sent as CLOB `fidelity`

    Returns:
        List of points, oldest first, each with:
        - timestamp: ISO 8601 UTC timestamp
        - probability: YES price at that time (0-1)

    Raises:
        PolymarketUnavailableError: Polymarket is down or blocking us
        PolymarketAPIError: Unknown market, or a market with no CLOB token
    """
    now = datetime.now(timezone.utc)
    if not end_date:
        end_date = now.strftime("%Y-%m-%d")
    if not start_date:
        start_date = (now - timedelta(days=30)).strftime("%Y-%m-%d")

    try:
        start_ts = int(datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
        end_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    except ValueError as e:
        raise PolymarketAPIError(f"Invalid history date: {e}")
    # end_date is inclusive, but never ask the CLOB for the future.
    end_ts = int(min(end_dt, now).timestamp())

    market = get_market_details(market_id)
    token_id = _first_clob_token_id(market)
    if not token_id:
        # No CLOB token means no order book and so no price history; say
        # "not found" rather than return an empty list that reads as "flat".
        raise PolymarketAPIError(f"Market {market_id} has no CLOB token id")

    url = f"{POLYMARKET_CLOB_API_URL}/prices-history"
    fidelity = HISTORY_FIDELITY_MINUTES.get(interval, HISTORY_FIDELITY_MINUTES["1d"])
    logger.info(f"Fetching market history: {market_id} ({start_date} to {end_date})")

    # Third-party write-ups report the CLOB answering 400 "interval is too
    # long" for a startTs/endTs window over 15 days, which our 404 mapping
    # would show as "not found" for the default 30-day request. Polymarket's
    # own spec lists no limit and we could not check live, so ask in windows
    # of at most HISTORY_WINDOW_SECONDS: harmless if there is no limit.
    by_ts: Dict[int, float] = {}
    chunk_start = start_ts
    while chunk_start < end_ts:
        chunk_end = min(chunk_start + HISTORY_WINDOW_SECONDS, end_ts)
        params = {
            "market": token_id,
            "startTs": chunk_start,
            "endTs": chunk_end,
            "fidelity": fidelity,
        }
        data = _make_request(url, params=params)
        raw_points = data.get("history") if isinstance(data, dict) else None
        if not isinstance(raw_points, list):
            # A 200 that isn't the documented shape means the CLOB changed or
            # is serving something else; that's an outage, not "no market".
            raise PolymarketUnavailableError("Unexpected prices-history answer")
        for point in raw_points:
            if not isinstance(point, dict):
                continue
            ts = to_finite_float(point.get("t"))
            prob = to_finite_float(point.get("p"))
            # NaN/inf would break the JSON answer; an out-of-range t would
            # raise in fromtimestamp. Skip such points instead of a 500.
            if ts is None or prob is None or not (0 <= ts <= _MAX_HISTORY_TS):
                continue
            by_ts[int(ts)] = prob
        chunk_start = chunk_end

    # Chunk edges can repeat a point, and the docstring promises oldest
    # first, so dedupe by timestamp and sort rather than trust CLOB order.
    return [
        {
            "timestamp": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(),
            "probability": by_ts[ts],
        }
        for ts in sorted(by_ts)
    ]


# Longest startTs/endTs window sent in one prices-history call (14 days, under
# the reported 15-day limit).
HISTORY_WINDOW_SECONDS = 14 * 24 * 3600
# Year 9999: beyond this datetime.fromtimestamp overflows.
_MAX_HISTORY_TS = 253402300799

# CLOB prices-history `fidelity` is the point spacing in minutes.
HISTORY_FIDELITY_MINUTES: Dict[str, int] = {"1h": 60, "1d": 1440, "1w": 10080}


def _first_clob_token_id(market: Dict) -> Optional[str]:
    """First (YES) CLOB token id of a Gamma market, or None.

    Gamma sends clobTokenIds as a JSON-encoded string ('["123", "456"]'),
    like outcomePrices; accept a real list too.
    """
    tokens = market.get("clobTokenIds") if isinstance(market, dict) else None
    if isinstance(tokens, str):
        try:
            tokens = json.loads(tokens)
        except ValueError:
            return None
    if isinstance(tokens, list) and tokens and tokens[0] not in (None, ""):
        return str(tokens[0])
    return None


# Our trending categories mapped to Polymarket Gamma tag slugs. Before T-406
# the category was never sent, so every category got the same newest-events
# list. "economics" has no tag of that name: Polymarket files these markets
# under its "Economy" section, slug "economy".
TRENDING_CATEGORY_TAGS: Dict[str, str] = {
    "finance": "finance",
    "crypto": "crypto",
    "politics": "politics",
    "economics": "economy",
}

# Gamma event/market fields holding volume over each window; ordering by the
# all-time "volume" would rank old long-running events, not trending ones.
TRENDING_VOLUME_FIELDS: Dict[str, str] = {
    "24h": "volume24hr",
    "7d": "volume1wk",
    "30d": "volume1mo",
}


def _window_volume(market: Dict, field: str) -> float:
    try:
        return float(market.get(field) or 0)
    except (TypeError, ValueError):
        return 0.0


def get_trending_markets(
    category: Optional[str] = None,
    limit: int = 20,
    time_window: str = "24h"
) -> List[Dict]:
    """
    Get trending markets by recent trading volume.

    Gamma ranks the events itself (order=<window volume field>), so this is
    the top of all active events in the category, not just the newest few
    re-sorted.

    Args:
        category: One of TRENDING_CATEGORY_TAGS, or None for every category
        limit: Number of markets to return
        time_window: '24h', '7d' or '30d'; picks the volume field to rank by

    Returns:
        List of markets sorted by volume over time_window, highest first

    Raises:
        ValueError: On an unknown category or time_window (refuse rather than
            silently answer for a different one)
    """
    if category is not None and category not in TRENDING_CATEGORY_TAGS:
        raise ValueError(f"Unknown Polymarket category: {category!r}")
    if time_window not in TRENDING_VOLUME_FIELDS:
        raise ValueError(f"Unknown time window: {time_window!r}")
    volume_field = TRENDING_VOLUME_FIELDS[time_window]

    try:
        markets = fetch_markets(
            active=True,
            limit=limit * 2,  # Fetch more to account for filtering
            tag_slug=TRENDING_CATEGORY_TAGS.get(category) if category else None,
            order=volume_field,
        )

        # Events arrive ranked by volume; rank the markets inside them the
        # same way (a market without its own window figure sorts last).
        markets.sort(key=lambda m: _window_volume(m, volume_field), reverse=True)
        return markets[:limit]

    except PolymarketAPIError:
        raise
    except Exception as e:
        logger.error(f"Error fetching trending markets: {e}")
        raise PolymarketAPIError(f"Failed to fetch trending markets: {e}")


def health_check() -> bool:
    """
    Check if Polymarket API is accessible.
    
    Returns:
        True if API is healthy, False otherwise
    """
    try:
        url = f"{POLYMARKET_API_BASE_URL}/markets"
        params = {"limit": 1}
        _make_request(url, params=params, timeout=5)
        return True
    except Exception as e:
        logger.error(f"Polymarket API health check failed: {e}")
        return False


# Utility functions for data processing

def extract_probability(market: Dict, outcome_index: int = 0) -> Optional[float]:
    """
    Extract implied probability from market data.
    
    Args:
        market: Market dictionary
        outcome_index: Index of outcome to get probability for (default: 0 for "Yes")
        
    Returns:
        Probability as float between 0 and 1, or None when the market carries
        no usable price (we refuse to show such a market as 50% odds).
    """
    market_id = market.get('id', 'unknown')
    question = market.get('question', market.get('event_title', 'N/A'))[:50]
    
    # Try lastTradePrice first (most recent actual price)
    if 'lastTradePrice' in market:
        try:
            price = float(market['lastTradePrice'])
            # lastTradePrice is already in 0-1 range
            prob = max(0.0, min(1.0, price))
            logger.debug(f"Market {market_id} '{question}': Using lastTradePrice={price:.4f} -> {prob:.4f}")
            return prob
        except (ValueError, TypeError) as e:
            logger.warning(f"Market {market_id}: Invalid lastTradePrice: {market.get('lastTradePrice')} - {e}")
    
    # Try outcomePrices array (string values that need conversion)
    outcome_prices = market.get('outcomePrices', [])
    # Gamma API returns this as a JSON-encoded string ('["0.53", "0.47"]'), not a
    # list, so indexing it yields the '[' character and every market fails to parse.
    if isinstance(outcome_prices, str):
        try:
            outcome_prices = json.loads(outcome_prices)
        except ValueError:
            outcome_prices = []
    if outcome_prices and outcome_index < len(outcome_prices):
        try:
            price_str = outcome_prices[outcome_index]
            price = float(price_str)
            # outcomePrices are already in 0-1 range (e.g., "0.055" = 5.5%)
            prob = max(0.0, min(1.0, price))
            logger.debug(f"Market {market_id} '{question}': Using outcomePrices[{outcome_index}]={price_str} -> {prob:.4f}")
            return prob
        except (ValueError, TypeError, IndexError) as e:
            logger.warning(f"Market {market_id}: Invalid outcomePrices: {outcome_prices} - {e}")
    
    # Try bestBid/bestAsk for current market price
    if 'bestBid' in market:
        try:
            price = float(market['bestBid'])
            prob = max(0.0, min(1.0, price))
            logger.debug(f"Market {market_id} '{question}': Using bestBid={price:.4f} -> {prob:.4f}")
            return prob
        except (ValueError, TypeError) as e:
            logger.warning(f"Market {market_id}: Invalid bestBid: {market.get('bestBid')} - {e}")
    
    # Try direct price field
    if 'price' in market:
        try:
            price = float(market['price'])
            if price > 1:
                price = price / 100
            prob = max(0.0, min(1.0, price))
            logger.debug(f"Market {market_id} '{question}': Using price={market.get('price')} -> {prob:.4f}")
            return prob
        except (ValueError, TypeError) as e:
            logger.warning(f"Market {market_id}: Invalid price: {market.get('price')} - {e}")
    
    # Try outcomes array
    outcomes = market.get('outcomes', [])
    if outcomes and outcome_index < len(outcomes):
        outcome = outcomes[outcome_index]
        
        # Handle case where outcome is a dict
        if isinstance(outcome, dict):
            price = outcome.get('price')
            try:
                price = float(price)
                if price > 1:
                    price = price / 100
                prob = max(0.0, min(1.0, price))
                logger.debug(f"Market {market_id} '{question}': Using outcomes[{outcome_index}].price={outcome.get('price')} -> {prob:.4f}")
                return prob
            except (ValueError, TypeError) as e:
                logger.warning(f"Market {market_id}: Invalid outcome price: {outcome.get('price')} - {e}")
    
    # Log all available price fields for debugging
    logger.warning(
        f"Market {market_id} '{question}': No valid probability found. "
        f"Available fields: lastTradePrice={market.get('lastTradePrice')}, "
        f"outcomePrices={market.get('outcomePrices')}, "
        f"bestBid={market.get('bestBid')}, "
        f"price={market.get('price')}, "
        f"outcomes={len(outcomes)} items"
    )
    
    # A 0.5 fallback here used to show price-less markets as coin flips.
    return None


def calculate_24h_change(market: Dict) -> Optional[float]:
    """
    Return the 24-hour probability change (e.g. 0.03 for +3pp), or None.

    The Gamma API sends this as ``oneDayPriceChange``; ``change_24h`` is kept
    only for already-normalised dicts. Returning 0.0 when neither exists hid
    every real move, so a missing value stays None.
    """
    for key in ('oneDayPriceChange', 'change_24h'):
        value = market.get(key)
        if value is None or value == '':
            continue
        try:
            return float(value)
        except (ValueError, TypeError):
            logger.warning(f"Market {market.get('id', 'unknown')}: Invalid {key}: {value!r}")
    return None


def format_market_for_display(market: Dict) -> Dict:
    """
    Format market data for frontend display.
    
    Args:
        market: Raw market data from API
        
    Returns:
        Formatted market dictionary
    """
    return {
        "id": market.get('id'),
        "question": market.get('question', ''),
        "description": market.get('description', ''),
        "probability": extract_probability(market),
        "change_24h": calculate_24h_change(market),
        "volume": market.get('volume', 0),
        "liquidity": market.get('liquidity', 0),
        "end_date": market.get('end_date', ''),
        "category": market.get('category', ''),
        "tags": market.get('tags', []),
        "active": market.get('active', True),
        "url": f"https://polymarket.com/event/{market.get('slug', market.get('id'))}"
    }

# Made with Bob
