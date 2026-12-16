"""
MarketDataLayer: data layer market implementation with cache and vendor routing.

App/agents → DataGateway → MarketDataLayer → (cache) → vendors
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, TypeVar

from config import (
    DATA_CACHE_TTL_ANALYST,
    DATA_CACHE_TTL_COMPANY,
    DATA_CACHE_TTL_EXTENDED,
    DATA_CACHE_TTL_FINANCIAL_CHARTS,
    DATA_CACHE_TTL_FINANCIAL_STATEMENTS,
    DATA_CACHE_TTL_FUNDAMENTALS,
    DATA_CACHE_TTL_FUND_INFO,
    DATA_CACHE_TTL_GLOBAL_NEWS,
    DATA_CACHE_TTL_HISTORICAL,
    DATA_CACHE_TTL_INDICATORS,
    DATA_CACHE_TTL_INSIDER_SENTIMENT,
    DATA_CACHE_TTL_INSIDER_TRANSACTIONS,
    DATA_CACHE_TTL_MARKET_MOVERS,
    DATA_CACHE_TTL_MARKET_OVERVIEW,
    DATA_CACHE_TTL_NEWS,
    DATA_CACHE_TTL_QUOTE,
    DATA_CACHE_TTL_SIMILAR_TICKERS,
    DATA_CACHE_TTL_STOCK_DATA,
)
from ai_engine.processing.numbers import to_positive_price
from services.data_cache import get_cached, get_cached_batch, get_cached_with_origin, refresh_cached

from data_layer.constants import MARKET_OVERVIEW_TICKERS, OVERVIEW_INTERNATIONAL_TICKERS
from data_layer.vendors import quote as quote_vendor
from data_layer.vendors import yahoo_query
from data_layer.vendors.yahoo_news import CACHE_VERSION, YahooNewsError
from data_layer.vendors.interface import (
    get_global_news as interface_get_global_news,
    get_indicators as interface_get_indicators,
    get_insider_sentiment as interface_get_insider_sentiment,
    get_ticker_data as interface_get_ticker_data,
)
from data_layer.vendors.reddit_utils import get_reddit_company_social_online
from data_layer.vendors.yfinance_fundamentals import (
    get_analyst_recommendations as yf_get_analyst_recommendations,
    get_company_info as yf_get_company_info,
    get_extended_info as yf_get_extended_info,
    get_financial_charts as yf_get_financial_charts,
    get_financial_statements as yf_get_financial_statements,
    get_fund_info as yf_get_fund_info,
    get_fundamentals_core as yf_get_fundamentals_core,
    get_insider_transactions_app_format as yf_get_insider_transactions,
    get_company_officers as yf_get_company_officers,
    FundamentalsProviderUnavailable,
)
from data_layer.vendors.yfinance_quotes import get_historical_app_format as yf_get_historical
from data_layer.vendors.yfinance_news_events import get_future_events as yf_get_future_events, get_news_app_format as yf_get_news

logger = logging.getLogger(__name__)
T = TypeVar("T")

_valid_ranges = ("1d", "1w", "1mo", "3mo", "6mo", "ytd")


def _check_range(range_: str) -> None:
    # Backstop for the router's Literal type (T-402): an unknown range used to be
    # swapped for "1d", so range=1y answered one-day moves that read as yearly ones.
    if range_ not in _valid_ranges:
        raise ValueError(f"Invalid range '{range_}'. Expected: {', '.join(_valid_ranges)}.")


def _valid_price(val: Any) -> bool:
    return to_positive_price(val) is not None


def _cached(key: str, ttl: float, fetch: Callable[[], T]) -> T:
    return get_cached(key, ttl, fetch)


class _EmptyMovers(Exception):
    """Yahoo answered, but every movers list was empty: nothing worth caching."""


def _has_movers(value: Any) -> bool:
    return isinstance(value, dict) and any(value.get(k) for k in ("gainers", "losers", "most_active"))


def _news_cache_key(ticker: str, lookback_days: int) -> str:
    # Bypass empty feeds cached by the retired Yahoo NCP endpoint.
    return f"news:{ticker.strip().upper()}:{CACHE_VERSION}:{lookback_days}"


def _quote_to_item(ticker: str, name: str, q: Optional[Dict]) -> Dict[str, Any]:
    if q is None:
        return {"ticker": ticker, "name": name, "price": None, "change": None, "changePercent": None}
    cp = q.get("current_price")
    dc = q.get("daily_change")
    dcp = q.get("daily_change_percent")
    return {
        "ticker": ticker,
        "name": name,
        "price": round(float(cp), 2) if cp is not None else None,
        "change": round(float(dc), 2) if dc is not None else None,
        "changePercent": round(float(dcp), 2) if dcp is not None else None,
    }


def _build_overview_items(
    by_group: Dict[str, List[tuple]],
    quotes: Dict[str, Dict],
    group_key: str,
) -> List[Dict[str, Any]]:
    items = [_quote_to_item(t, name, quotes.get(t)) for t, name in by_group[group_key]]
    items.sort(key=lambda x: abs(x.get("changePercent") or 0), reverse=True)
    return items


_SECTION_GROUP_KEYS = {
    "indices": "indices",
    "sectors": "sectors",
    "regions": "international",
    "international": "international",
    "commodities": "commodities",
}


def _section_group_key(section: str) -> str:
    normalized = section.lower()
    if normalized not in _SECTION_GROUP_KEYS:
        raise ValueError(f"Invalid section '{section}'. Expected: indices, sectors, regions, commodities.")
    return _SECTION_GROUP_KEYS[normalized]


def _has_any_price(value: Dict[str, Any]) -> bool:
    for k in ("indices", "sectors", "international", "commodities", "items"):
        for item in value.get(k) or []:
            if _valid_price(item.get("price")):
                return True
    return False


def _priced_or_raise(value: Dict[str, Any], what: str) -> Dict[str, Any]:
    # The quote batch gives None for every symbol when Yahoo is down, so the overview
    # came back with every price blank and was cached for 10 minutes; the keys the
    # refresher never refills (the API default, the Regional Map's limit 100) stayed
    # blank after Yahoo recovered (T-290). Raising keeps it out of the cache and the
    # router answers 503. A page with no items at all (offset past the end) is a real
    # answer, not an outage, so it is returned as is.
    has_items = any(value.get(k) for k in ("indices", "sectors", "international", "commodities", "items"))
    if has_items and not _has_any_price(value):
        raise FundamentalsProviderUnavailable(f"{what} unavailable: no prices from the quote provider")
    return value


# v2 skips the "name = ticker, sector N/A" / all-None entries v1 cached during Yahoo outages (T-275).
_COMPANY_KEY = "company:v2:"
_EXTENDED_KEY = "extended:v2:"


def _is_default_profile(ticker: str, info: Dict[str, Any]) -> bool:
    return info.get("name") == ticker and info.get("sector") == "N/A"


def _fetch_company_info(ticker: str) -> Dict[str, Any]:
    """Raises FundamentalsProviderUnavailable when neither Yahoo client answered."""
    ticker = ticker.upper()
    try:
        info = yahoo_query.get_company_info_batch([ticker]).get(ticker)
    except FundamentalsProviderUnavailable as e:
        logger.warning("yahooquery company profile failed for %s, trying yfinance: %s", ticker, e)
        info = None
    if info and not _is_default_profile(ticker, info):
        return info
    return yf_get_company_info(ticker)


class MarketDataLayer:
    """Cache + vendor routing."""

    def get_quote(self, ticker: str) -> Optional[Dict[str, Any]]:
        """Single-ticker quote with full fields (bid/ask, day high/low, 52-week range).
        Uses quote_full: cache key so batch-quote cache (limited fields) does not override."""
        def fetch():
            q = quote_vendor.get_quote(ticker)
            return q if q and _valid_price(q.get("current_price")) else None
        return _cached(f"quote_full:{ticker.upper()}", DATA_CACHE_TTL_QUOTE, fetch)

    def get_quotes_batch(self, tickers: List[str]) -> Dict[str, Optional[Dict[str, Any]]]:
        if not tickers:
            return {}
        tickers = [t.upper() for t in tickers]
        key_ttl = [(f"quote:{t}", DATA_CACHE_TTL_QUOTE) for t in tickers]

        def batch_fetch(missing: List[str]) -> Dict[str, Optional[Dict[str, Any]]]:
            to_fetch = [k.replace("quote:", "") for k in missing]
            batch = quote_vendor.get_quotes_batch(to_fetch)
            result: Dict[str, Optional[Dict[str, Any]]] = {}
            for k in missing:
                t = k.replace("quote:", "")
                q = batch.get(t)
                result[k] = q if q and _valid_price(q.get("current_price")) else None
            return result
        raw = get_cached_batch(key_ttl, batch_fetch)
        return {k.replace("quote:", ""): raw[k] for k in raw}

    def get_historical(self, ticker: str, period: str = "6mo", interval: str = "1d") -> Dict[str, Any]:
        # Raises on a Yahoo outage instead of answering count 0 (T-274); v2 skips the empty
        # answers v1 cached when yfinance hid a failed request behind an empty table.
        return _cached(f"historical:v3:{ticker.upper()}:{period}:{interval}", DATA_CACHE_TTL_HISTORICAL,
                      lambda: yf_get_historical(ticker, period=period, interval=interval))

    def get_news(self, ticker: str, lookback_days: int = 7) -> Dict[str, Any]:
        ticker = ticker.strip().upper()

        def fetch():
            result = yf_get_news(ticker, lookback_days=lookback_days)
            if result.get("error"):
                raise YahooNewsError(result["error"])
            return result

        try:
            return _cached(_news_cache_key(ticker, lookback_days), DATA_CACHE_TTL_NEWS, fetch)
        except Exception as exc:
            # Catch outside the cache: failed requests must be retried, not stored.
            logger.warning("News search failed for %s", ticker, exc_info=True)
            return {"ticker": ticker, "date": datetime.now().date().isoformat(),
                    "articles": [], "count": 0, "error": str(exc)}

    def get_news_batch(self, tickers: List[str], lookback_days: int = 7) -> Dict[str, Any]:
        normalized = list(dict.fromkeys(t.strip().upper() for t in tickers if t.strip()))
        if not normalized:
            return {"articles": [], "count": 0}
        # Use the same per-ticker cache and failure policy as streaming and agents.
        results = {}
        with ThreadPoolExecutor(max_workers=min(8, len(normalized))) as executor:
            futures = {executor.submit(self.get_news, t, lookback_days): t for t in normalized}
            for future in as_completed(futures):
                results[futures[future]] = future.result()

        by_key: Dict[str, Dict] = {}
        errors = {}
        for ticker in normalized:
            payload = results[ticker]
            if payload.get("error"):
                errors[ticker] = payload["error"]
            for article in payload.get("articles") or []:
                key = article.get("uuid") or article.get("link")
                if not key:
                    continue
                if key in by_key:
                    if ticker not in by_key[key]["tickers"]:
                        by_key[key]["tickers"].append(ticker)
                else:
                    by_key[key] = {**article, "tickers": [ticker]}
        articles = sorted(by_key.values(), key=lambda a: a.get("published_timestamp") or 0, reverse=True)
        result = {"articles": articles, "count": len(articles)}
        if errors:
            result["errors"] = errors
        return result

    def get_insider_transactions(self, ticker: str, limit: int = 50) -> Dict[str, Any]:
        # The fetcher raises on a Yahoo outage and the cache never stores an exception (T-264);
        # v3 skips the empty lists v2 cached when yfinance hid a Yahoo HTTP error (T-271).
        return _cached(f"insider_transactions:v3:{ticker.upper()}:{limit}", DATA_CACHE_TTL_INSIDER_TRANSACTIONS,
                      lambda: yf_get_insider_transactions(ticker, limit=limit))

    def get_company_info(self, ticker: str) -> Dict[str, Any]:
        # The fetcher raises on an outage and the cache never stores an exception, so the
        # next call tries again instead of serving N/A defaults for 24h (T-275).
        return _cached(f"{_COMPANY_KEY}{ticker.upper()}", DATA_CACHE_TTL_COMPANY, lambda: _fetch_company_info(ticker))

    def get_company_info_batch(self, tickers: List[str]) -> Dict[str, Dict[str, Any]]:
        """Profiles for the tickers that answered. A ticker both Yahoo clients failed on is
        left out (and not cached); callers only use this to decorate lists with names/sectors."""
        if not tickers:
            return {}
        tickers = [t.upper() for t in tickers]
        key_ttl = [(f"{_COMPANY_KEY}{t}", DATA_CACHE_TTL_COMPANY) for t in tickers]

        def batch_fetch(missing: List[str]) -> Dict[str, Dict[str, Any]]:
            to_fetch = [k[len(_COMPANY_KEY):] for k in missing]
            try:
                batch = yahoo_query.get_company_info_batch(to_fetch)
            except FundamentalsProviderUnavailable as e:
                logger.warning("yahooquery company profiles failed, trying yfinance per ticker: %s", e)
                batch = {}
            out: Dict[str, Dict[str, Any]] = {}
            for t in to_fetch:
                info = batch.get(t)
                if not info or _is_default_profile(t, info):
                    try:
                        info = yf_get_company_info(t)
                    except FundamentalsProviderUnavailable as e:
                        logger.warning("company profile unavailable for %s: %s", t, e)
                        continue
                out[f"{_COMPANY_KEY}{t}"] = info
            return out
        raw = get_cached_batch(key_ttl, batch_fetch)
        return {k[len(_COMPANY_KEY):]: raw[k] for k in raw if raw.get(k)}

    def get_extended_info(self, ticker: str) -> Dict[str, Any]:
        return _cached(f"{_EXTENDED_KEY}{ticker.upper()}", DATA_CACHE_TTL_EXTENDED, lambda: yf_get_extended_info(ticker))

    def get_fund_info(self, ticker: str) -> Dict[str, Any]:
        return _cached(f"fund_info:v2:{ticker.upper()}", DATA_CACHE_TTL_FUND_INFO, lambda: yf_get_fund_info(ticker))

    # The three fetchers below raise FundamentalsProviderUnavailable when Yahoo is down,
    # and the cache never stores an exception, so the next call retries. Before T-211 one
    # timeout was cached for 24h as empty/"error" data. v2 skips entries v1 saved that way.
    def get_fundamentals(self, ticker: str) -> Dict[str, Any]:
        def fetch():
            tu = ticker.upper()
            curr = datetime.now().strftime("%Y-%m-%d")
            data = yf_get_fundamentals_core(tu, curr)
            return {"ticker": tu, "date": curr, "fundamentals": data}
        return _cached(f"fundamentals:v2:{ticker.upper()}", DATA_CACHE_TTL_FUNDAMENTALS, fetch)

    def get_financial_statements(self, ticker: str, statement_type: str = "all", freq: str = "quarterly") -> Dict[str, Any]:
        # v3: each entry holds only the asked-for freq's reports, both only for freq=both (T-318); v2 always held both.
        return _cached(f"fs:v3:{ticker.upper()}:{statement_type}:{freq}", DATA_CACHE_TTL_FINANCIAL_STATEMENTS,
                      lambda: yf_get_financial_statements(ticker, statement_type=statement_type, freq=freq))

    def get_financial_charts(self, ticker: str, freq: str = "annual") -> Dict[str, Any]:
        return _cached(f"charts:v2:{ticker.upper()}:{freq}", DATA_CACHE_TTL_FINANCIAL_CHARTS,
                      lambda: yf_get_financial_charts(ticker, freq=freq))

    def get_ticker_data(self, ticker: str, start_date: str, end_date: str) -> str:
        # Raises on a Yahoo outage instead of answering "No data found" (T-272); v2 skips the
        # "No data found" v1 cached when yfinance hid a failed request behind an empty table.
        return _cached(f"ticker_data:v2:{ticker.upper()}:{start_date}:{end_date}", DATA_CACHE_TTL_STOCK_DATA,
                      lambda: interface_get_ticker_data(ticker, start_date, end_date))

    def get_analyst_recommendations(self, ticker: str) -> Dict[str, Any]:
        # Raises on a Yahoo outage instead of answering "0 analysts" (T-264); v8 skips the
        # "0 analysts" v7 cached when yfinance hid a Yahoo HTTP error behind an empty table (T-271).
        return _cached(f"analyst:v8:{ticker.upper()}", DATA_CACHE_TTL_ANALYST, lambda: yf_get_analyst_recommendations(ticker))

    def get_future_events(self, ticker: str) -> Dict[str, Any]:
        # yf_get_future_events raises when Yahoo fails, and the cache never stores an
        # exception, so the next call retries. v2 skipped the "no events" payloads that
        # v1 cached from failed fetches; v3 skips the empty earnings that v2 cached
        # while earnings were read only from Yahoo's stale earnings history.
        result = _cached(f"future_events:v3:{ticker.upper()}", DATA_CACHE_TTL_ANALYST, lambda: yf_get_future_events(ticker))
        # The docs promise available: true on success, matching the failure marker's
        # available: False. Added here, after the cache, so payloads already stored
        # under v2 without the field get it too. Copy so the cached dict isn't mutated.
        if isinstance(result, dict) and result.get("available") is not False:
            result = {**result, "available": True}
        return result

    def get_similar_tickers(self, ticker: str, limit: int = 10, offset: int = 0) -> Dict[str, Any]:
        # Only the slow-changing peer list (sector, industry, fundamentals) is cached for 24h.
        # Prices are filled after the cache from the 5-min quote cache: v3 froze peers'
        # prices for a day next to a live price for the stock itself (T-278), so v4 skips it.
        result = _cached(f"similar_tickers:v4:{ticker.upper()}:{limit}:{offset}", DATA_CACHE_TTL_SIMILAR_TICKERS,
                         lambda: yahoo_query.get_similar_tickers(ticker, limit=limit, offset=offset))
        rows = result.get("similar_tickers") if isinstance(result, dict) else None
        if not rows:
            return result
        symbols = [r["ticker"] for r in rows if isinstance(r, dict) and r.get("ticker")]
        try:
            quotes = self.get_quotes_batch(symbols) if symbols else {}
        except Exception as e:
            logger.warning("Similar tickers quote fetch failed for %s: %s", ticker, e)
            quotes = {}
        live_rows = []
        for row in rows:
            if not isinstance(row, dict):
                live_rows.append(row)
                continue
            q = quotes.get(row.get("ticker")) if isinstance(quotes, dict) else None
            # Copies, so the cached dict is never changed. A failed quote leaves None
            # rather than an old price.
            live_rows.append({
                **row,
                "current_price": q.get("current_price") if isinstance(q, dict) else None,
                "change_percent": q.get("daily_change_percent") if isinstance(q, dict) else None,
            })
        return {**result, "similar_tickers": live_rows}

    def get_daily_market_movers(self, count: int = 8) -> Dict[str, Any]:
        # A Yahoo outage (FundamentalsProviderUnavailable from the vendor, T-280) is let
        # through on purpose: the /market-movers route turns it into a 503, so the chat
        # agent and daily briefing no longer read an outage as "no movers today" (T-282).
        # _cached does not store a raised error, so the next request retries Yahoo.
        # A working Yahoo that answers all-empty lists (a weekend can really have none)
        # is a real answer: return it, but don't cache it, so the entry fills as soon as
        # movers appear. Counts other than 8/16/24 (e.g. 6 on the portfolio dashboard)
        # are never pre-filled by the refresher and always come through here.
        def fetch() -> Dict[str, Any]:
            value = yahoo_query.get_daily_market_movers(count)
            if not _has_movers(value):
                raise _EmptyMovers()
            return value

        try:
            return _cached(f"market_movers:{count}", DATA_CACHE_TTL_MARKET_MOVERS, fetch)
        except _EmptyMovers:
            logger.warning("Market movers came back empty for count=%s; not caching", count)
            return {"gainers": [], "losers": [], "most_active": []}

    def get_company_officers(self, ticker: str) -> Dict[str, Any]:
        return _cached(f"company_officers:v2:{ticker.upper()}", DATA_CACHE_TTL_COMPANY, lambda: yf_get_company_officers(ticker))

    def get_indicators(self, ticker: str, indicator: str, curr_date: str, look_back_days: int = 30) -> str:
        # v2 (T-281): a Yahoo outage used to be cached here as a table of blank values.
        return _cached(f"indicators:v2:{ticker.upper()}:{indicator}:{curr_date}:{look_back_days}", DATA_CACHE_TTL_INDICATORS,
                      lambda: interface_get_indicators(ticker, indicator, curr_date, look_back_days))

    def get_global_news(self, curr_date: str, lookback_days: int = 7, limit: int = 10, query: Optional[str] = None) -> str:
        return _cached(f"global_news:{CACHE_VERSION}:{curr_date}:{lookback_days}:{limit}:{query or ''}", DATA_CACHE_TTL_GLOBAL_NEWS,
                      lambda: interface_get_global_news(curr_date, lookback_days, limit, query=query))

    def get_insider_sentiment(self, ticker: str, curr_date: str) -> str:
        return _cached(f"insider_sentiment:{ticker.upper()}:{curr_date}", DATA_CACHE_TTL_INSIDER_SENTIMENT,
                      lambda: interface_get_insider_sentiment(ticker, curr_date))

    def get_reddit_company_social(
        self, ticker: str, start_date: str, end_date: str, search_terms: list[str]
    ) -> str:
        """Reddit company social/discussion feed from finance subreddits. search_terms from agent (e.g. company name + ticker)."""
        # A Reddit outage (no keys, every subreddit failed) raises RedditUnavailable, which
        # _cached does not store, so the next call retries instead of serving 15 minutes of
        # "" that reads as "no chatter" (T-365). A real empty answer is still cached.
        terms_key = ",".join(sorted(t.strip() for t in search_terms if t and t.strip()))
        return _cached(
            f"reddit_company_social:{ticker.upper()}:{start_date}:{end_date}:{terms_key}",
            DATA_CACHE_TTL_NEWS,
            lambda: get_reddit_company_social_online(ticker.upper(), start_date, end_date, search_terms),
        )

    def get_market_overview(
        self,
        limit_indices: int = 50,
        offset_indices: int = 0,
        limit_sectors: int = 50,
        offset_sectors: int = 0,
        limit_regions: int = 50,
        offset_regions: int = 0,
        limit_commodities: int = 50,
        offset_commodities: int = 0,
        range_: str = "1d",
    ) -> Dict[str, Any]:
        key = f"market_overview:{range_}:{limit_indices}:{offset_indices}:{limit_sectors}:{offset_sectors}:{limit_regions}:{offset_regions}:{limit_commodities}:{offset_commodities}"
        return _cached(key, DATA_CACHE_TTL_MARKET_OVERVIEW,
                      lambda: _priced_or_raise(
                          self._do_market_overview(limit_indices, offset_indices, limit_sectors, offset_sectors,
                                                   limit_regions, offset_regions, limit_commodities, offset_commodities, range_),
                          "Market overview"))

    def _do_market_overview(
        self,
        limit_indices: int,
        offset_indices: int,
        limit_sectors: int,
        offset_sectors: int,
        limit_regions: int,
        offset_regions: int,
        limit_commodities: int,
        offset_commodities: int,
        range_: str,
    ) -> Dict[str, Any]:
        _check_range(range_)
        use_overview_regions = limit_regions <= 18
        by_group: Dict[str, List[tuple]] = {"indices": [], "sectors": [], "international": [], "commodities": []}
        for gk, t, n in MARKET_OVERVIEW_TICKERS:
            if gk == "international" and use_overview_regions:
                continue
            by_group[gk].append((t.upper(), n))
        if use_overview_regions:
            for _, t, n in OVERVIEW_INTERNATIONAL_TICKERS:
                by_group["international"].append((t.upper(), n))

        quotes: Dict[str, Dict] = {}
        for gk in ("indices", "sectors", "international", "commodities"):
            ticks = [t for t, _ in by_group[gk]]
            if ticks:
                for t, q in quote_vendor.get_quotes_batch_with_range(ticks, range_=range_).items():
                    if q:
                        quotes[t] = q
        if not quotes:
            src = OVERVIEW_INTERNATIONAL_TICKERS if use_overview_regions else MARKET_OVERVIEW_TICKERS
            all_ticks = list({t.upper() for _, t, _ in src})
            if all_ticks:
                for t, q in quote_vendor.get_quotes_batch_with_range(all_ticks, range_=range_).items():
                    if q:
                        quotes[t] = q

        idx = _build_overview_items(by_group, quotes, "indices")
        sec = _build_overview_items(by_group, quotes, "sectors")
        intl = _build_overview_items(by_group, quotes, "international")
        comm = _build_overview_items(by_group, quotes, "commodities")
        return {
            "indices": idx[offset_indices:offset_indices + limit_indices],
            "sectors": sec[offset_sectors:offset_sectors + limit_sectors],
            "international": intl[offset_regions:offset_regions + limit_regions],
            "commodities": comm[offset_commodities:offset_commodities + limit_commodities],
            "totalIndices": len(idx),
            "totalSectors": len(sec),
            "totalRegions": len(intl),
            "totalCommodities": len(comm),
        }

    def get_market_overview_section(self, section: str, limit: int = 50, offset: int = 0, range_: str = "1d") -> Dict[str, Any]:
        _check_range(range_)
        group_key = _section_group_key(section)
        key = f"market_overview_section:{section}:{range_}:{limit}:{offset}"
        value, from_cache = get_cached_with_origin(key, DATA_CACHE_TTL_MARKET_OVERVIEW,
                                                   lambda: _priced_or_raise(
                                                       self._do_market_overview_section(group_key, limit, offset, range_),
                                                       f"Market overview section {section}"))
        logger.info("Market overview section %s (section=%s, range=%s)", "cache" if from_cache else "fetch", section, range_)
        return value

    def _do_market_overview_section(self, group_key: str, limit: int, offset: int, range_: str) -> Dict[str, Any]:
        group_tickers = [(t.upper(), n) for g, t, n in MARKET_OVERVIEW_TICKERS if g == group_key]
        if not group_tickers:
            sec = "regions" if group_key == "international" else group_key
            return {"section": sec, "items": [], "total": 0}
        ticks = list({t for t, _ in group_tickers})
        batch = quote_vendor.get_quotes_batch_with_range(ticks, range_=range_)
        quotes = {t: batch.get(t) for t in ticks}
        items = _build_overview_items({group_key: group_tickers}, quotes, group_key)
        sec = "regions" if group_key == "international" else group_key
        return {"section": sec, "items": items[offset:offset + limit], "total": len(items)}

    def refresh_market_overview_cache(self) -> None:
        # The warmer must call the uncached _do_* builders. The public getters
        # are cached under these very keys, so calling them here just returned
        # the cached value and re-saved it with a fresh TTL every 5 minutes:
        # the entry never expired and the Market page showed the first prices
        # after startup forever.
        # The limits (6 tiles per page, 15 for the indices/regions sections)
        # must match TILES_PER_PAGE and the section limits in the frontend's
        # NewMarketView.tsx, or the warmed keys are never the ones requested.
        limit = 6
        for r in ("1d", "1w", "1mo", "6mo", "ytd"):
            key = f"market_overview:{r}:{limit}:0:{limit}:0:{limit}:0:{limit}:0"
            value = self._do_market_overview(limit, 0, limit, 0, limit, 0, limit, 0, r)
            self._store_if_priced(key, value)
        for sec, sl in (("regions", 15), ("indices", 15)):
            group_key = _section_group_key(sec)
            for r in ("1d", "1w", "1mo", "6mo", "ytd"):
                key = f"market_overview_section:{sec}:{r}:{sl}:0"
                value = self._do_market_overview_section(group_key, sl, 0, r)
                self._store_if_priced(key, value)

    @staticmethod
    def _store_if_priced(key: str, value: Dict[str, Any]) -> None:
        # A vendor outage gives back items with no prices at all. Saving that
        # would replace good data with blanks, so keep the old entry until its
        # normal expiry instead. A partly-filled result is saved as is.
        if not _has_any_price(value):
            logger.warning("Market overview refresh got no prices for %s; keeping the cached entry", key)
            return
        refresh_cached(key, DATA_CACHE_TTL_MARKET_OVERVIEW, lambda: value)

    def refresh_market_movers_cache(self) -> None:
        # Same reason as _store_if_priced: refresh_cached always writes, so an outage
        # (a raise) or Yahoo's all-empty screener answer used to replace good movers
        # with blank lists every 5 minutes (T-280). Keep the old entry until it expires.
        for count in (8, 16, 24):
            key = f"market_movers:{count}"
            try:
                value = yahoo_query.get_daily_market_movers(count)
            except FundamentalsProviderUnavailable as e:
                logger.warning("Market movers refresh failed for %s (%s); keeping the cached entry", key, e)
                continue
            if not _has_movers(value):
                logger.warning("Market movers refresh got empty lists for %s; keeping the cached entry", key)
                continue
            refresh_cached(key, DATA_CACHE_TTL_MARKET_MOVERS, lambda v=value: v)
