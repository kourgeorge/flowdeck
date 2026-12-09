"""
Tests for MarketDataLayer (backend/data_layer/market.py).
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from ai_engine.processing.numbers import to_positive_price
from data_layer.market import MarketDataLayer, _valid_price, _quote_to_item
from services import data_cache
from services.data_cache import clear_cache


def _full_quote(ticker: str) -> dict:
    """Quote with all fields (as returned by get_quote / ticker.info)."""
    return {
        "current_price": 395.55,
        "daily_change": -6.31,
        "daily_change_percent": -1.57,
        "bid_price": 395.21,
        "ask_price": 395.89,
        "bid_size": 100,
        "ask_size": 200,
        "volume": 26_350_249,
        "previous_close": 401.86,
        "day_high": 404.8,
        "day_low": 392.1,
        "fifty_two_week_high": 555.45,
        "fifty_two_week_low": 302.0,
    }


def _batch_quote(ticker: str) -> dict:
    """Quote with limited fields (as returned by get_quotes_batch / yf.download)."""
    return {
        "current_price": 395.55,
        "daily_change": -6.31,
        "daily_change_percent": -1.57,
        "volume": 26_350_249,
        "previous_close": 401.86,
        "bid_price": None,
        "ask_price": None,
        "day_high": None,
        "day_low": None,
        "fifty_two_week_high": None,
        "fifty_two_week_low": None,
    }



def _use_isolated_cache(case: unittest.TestCase) -> None:
    """Swap the shared on-disk cache for an empty in-memory one for this test.

    clear_cache() is a no-op while the store is still unset, and the lazily
    created store then opens the persistent backend/data_cache.sqlite, where
    news:AAPL entries left by earlier runs (1h TTL) or concurrent processes
    are served instead of the mocked fetch. That made call_count / ticker
    assertions fail intermittently.
    """
    original = data_cache._store
    data_cache._store = data_cache._TTLStore(maxsize=128)
    clear_cache()

    def restore() -> None:
        data_cache._store = original

    case.addCleanup(restore)


class TestValidPrice(unittest.TestCase):
    def test_valid_price_accepts_positive_float(self) -> None:
        self.assertTrue(_valid_price(100.5))
        self.assertTrue(_valid_price(1))

    def test_valid_price_rejects_none_zero_nan(self) -> None:
        self.assertFalse(_valid_price(None))
        self.assertFalse(_valid_price(0))
        self.assertFalse(_valid_price(float("nan")))

    def test_valid_price_rejects_infinity_and_bool(self) -> None:
        # The old market.py copy only checked > 0 and not NaN, so inf passed.
        self.assertFalse(_valid_price(float("inf")))
        self.assertFalse(_valid_price(True))


def test_to_positive_price() -> None:
    assert to_positive_price(None) is None
    assert to_positive_price("") is None
    assert to_positive_price("12.5") == 12.5
    assert to_positive_price(0) is None
    assert to_positive_price(-1) is None
    assert to_positive_price(float("nan")) is None
    assert to_positive_price(float("inf")) is None
    assert to_positive_price(True) is None


class TestQuoteToItem(unittest.TestCase):
    def test_quote_to_item_with_quote(self) -> None:
        q = {"current_price": 100.5, "daily_change": 2.0, "daily_change_percent": 2.03}
        item = _quote_to_item("AAPL", "Apple", q)
        self.assertEqual(item["ticker"], "AAPL")
        self.assertEqual(item["name"], "Apple")
        self.assertEqual(item["price"], 100.5)
        self.assertEqual(item["change"], 2.0)
        self.assertEqual(item["changePercent"], 2.03)

    def test_quote_to_item_with_none(self) -> None:
        item = _quote_to_item("AAPL", "Apple", None)
        self.assertEqual(item["ticker"], "AAPL")
        self.assertEqual(item["price"], None)
        self.assertEqual(item["change"], None)
        self.assertEqual(item["changePercent"], None)


class TestMarketDataLayerQuote(unittest.TestCase):
    """Tests for get_quote and get_quotes_batch, including cache isolation."""

    def setUp(self) -> None:
        _use_isolated_cache(self)

    @patch("data_layer.market.quote_vendor.get_quote")
    @patch("data_layer.market.get_cached")
    def test_get_quote_uses_quote_full_cache_key(
        self, mock_get_cached: object, mock_get_quote: object
    ) -> None:
        """get_quote must use quote_full:{ticker} so batch cache does not override."""
        mock_get_cached.side_effect = lambda key, ttl, fetch: fetch()
        mock_get_quote.return_value = _full_quote("MSFT")

        layer = MarketDataLayer()
        result = layer.get_quote("MSFT")

        mock_get_quote.assert_called_once_with("MSFT")
        mock_get_cached.assert_called_once()
        call_args = mock_get_cached.call_args[0]
        self.assertEqual(call_args[0], "quote_full:MSFT")

    @patch("data_layer.market.quote_vendor.get_quote")
    @patch("data_layer.market.get_cached")
    def test_get_quote_returns_full_fields(
        self, mock_get_cached: object, mock_get_quote: object
    ) -> None:
        """get_quote returns bid/ask, day_high, day_low, 52-week range."""
        mock_get_cached.side_effect = lambda key, ttl, fetch: fetch()
        mock_get_quote.return_value = _full_quote("MSFT")

        layer = MarketDataLayer()
        result = layer.get_quote("MSFT")

        self.assertIsNotNone(result)
        self.assertEqual(result["current_price"], 395.55)
        self.assertEqual(result["bid_price"], 395.21)
        self.assertEqual(result["ask_price"], 395.89)
        self.assertEqual(result["day_high"], 404.8)
        self.assertEqual(result["day_low"], 392.1)
        self.assertEqual(result["fifty_two_week_high"], 555.45)
        self.assertEqual(result["fifty_two_week_low"], 302.0)

    @patch("data_layer.market.quote_vendor.get_quotes_batch")
    @patch("data_layer.market.get_cached_batch")
    def test_get_quotes_batch_uses_quote_cache_key(
        self, mock_get_cached_batch: object, mock_get_quotes_batch: object
    ) -> None:
        """get_quotes_batch uses quote:{ticker} (not quote_full)."""
        def passthrough(keys, batch_fn):
            return batch_fn([f"quote:{k}" for k in ["MSFT", "AAPL"]])

        mock_get_cached_batch.side_effect = passthrough
        mock_get_quotes_batch.return_value = {
            "MSFT": _batch_quote("MSFT"),
            "AAPL": _batch_quote("AAPL"),
        }

        layer = MarketDataLayer()
        result = layer.get_quotes_batch(["MSFT", "AAPL"])

        mock_get_quotes_batch.assert_called_once_with(["MSFT", "AAPL"])
        self.assertEqual(result["MSFT"]["current_price"], 395.55)
        self.assertEqual(result["AAPL"]["current_price"], 395.55)

    @patch("data_layer.market.quote_vendor.get_quote")
    @patch("data_layer.market.quote_vendor.get_quotes_batch")
    @patch("data_layer.market.get_cached")
    @patch("data_layer.market.get_cached_batch")
    def test_batch_then_single_quote_returns_full_data(
        self,
        mock_get_cached_batch: object,
        mock_get_cached: object,
        mock_get_quotes_batch: object,
        mock_get_quote: object,
    ) -> None:
        """After batch warm, get_quote still returns full data (cache keys are isolated)."""
        call_count = {"get_cached": 0, "get_cached_batch": 0}

        def cached_impl(key, ttl, fetch):
            call_count["get_cached"] += 1
            return fetch()

        def cached_batch_impl(key_ttl, batch_fn):
            call_count["get_cached_batch"] += 1
            keys = [k for k, _ in key_ttl]
            return batch_fn(keys)

        mock_get_cached.side_effect = cached_impl
        mock_get_cached_batch.side_effect = cached_batch_impl
        mock_get_quotes_batch.return_value = {"MSFT": _batch_quote("MSFT")}
        mock_get_quote.return_value = _full_quote("MSFT")

        layer = MarketDataLayer()

        # Simulate batch warm (homepage)
        batch_result = layer.get_quotes_batch(["MSFT"])
        self.assertEqual(batch_result["MSFT"]["day_high"], None)  # batch has no day_high

        # Single quote must fetch full data (quote_full: key, not quote:)
        single_result = layer.get_quote("MSFT")
        self.assertIsNotNone(single_result)
        self.assertEqual(single_result["day_high"], 404.8)
        self.assertEqual(single_result["bid_price"], 395.21)
        self.assertEqual(single_result["fifty_two_week_high"], 555.45)


class TestMarketDataLayerNews(unittest.TestCase):
    def setUp(self) -> None:
        _use_isolated_cache(self)

    @patch("data_layer.market.yf_get_news")
    def test_get_news_batch_dedupes_articles_and_tickers(
        self,
        mock_yf_get_news: object,
    ) -> None:
        mock_yf_get_news.side_effect = lambda ticker, lookback_days=7: {
            "ticker": ticker,
            "articles": [
                {
                    "uuid": "shared-story",
                    "title": "Shared story",
                    "publisher": "Reuters",
                    "link": "https://example.com/shared",
                    "published_time": "2026-03-20 10:00:00",
                    "published_timestamp": 1_763_468_400,
                    "type": "story",
                    "thumbnail": None,
                },
                {
                    "uuid": f"{ticker}-solo",
                    "title": f"{ticker} solo story",
                    "publisher": "Bloomberg",
                    "link": f"https://example.com/{ticker.lower()}",
                    "published_time": "2026-03-20 09:00:00",
                    "published_timestamp": 1_763_464_800,
                    "type": "story",
                    "thumbnail": None,
                },
            ],
            "count": 2,
        }

        layer = MarketDataLayer()
        result = layer.get_news_batch(["AAPL", "MSFT", "AAPL"])

        self.assertEqual(mock_yf_get_news.call_count, 2)
        mock_yf_get_news.assert_any_call("AAPL", lookback_days=7)
        mock_yf_get_news.assert_any_call("MSFT", lookback_days=7)
        self.assertEqual(result["count"], 3)

        shared = next(article for article in result["articles"] if article["uuid"] == "shared-story")
        self.assertEqual(shared["tickers"], ["AAPL", "MSFT"])

    @patch("data_layer.market.get_cached")
    def test_get_news_batch_uses_news_cache_keys(
        self,
        mock_get_cached: object,
    ) -> None:
        captured_keys: list[str] = []

        def cached_impl(key, ttl, fetch):
            captured_keys.append(key)
            return {}

        mock_get_cached.side_effect = cached_impl

        layer = MarketDataLayer()
        layer.get_news_batch(["AAPL", "MSFT"], lookback_days=5)

        self.assertEqual(
            sorted(captured_keys),
            ["news:AAPL:yahoo-search-v1:5", "news:MSFT:yahoo-search-v1:5"],
        )


class TestMarketDataLayerRedditCompanySocial(unittest.TestCase):
    """Tests for get_reddit_company_social (Reddit vendor)."""

    def setUp(self) -> None:
        _use_isolated_cache(self)

    @patch("data_layer.market.get_reddit_company_social_online")
    @patch("data_layer.market.get_cached")
    def test_get_reddit_company_social_returns_vendor_string(
        self, mock_get_cached: object, mock_reddit: object
    ) -> None:
        mock_get_cached.side_effect = lambda key, ttl, fetch: fetch()
        mock_reddit.return_value = "## AAPL Reddit (social), from 2025-01-01 to 2025-01-15:\n\n### Post title\n\nBody."

        layer = MarketDataLayer()
        result = layer.get_reddit_company_social(
            "AAPL", "2025-01-01", "2025-01-15", search_terms=["Apple", "AAPL"]
        )

        self.assertIsInstance(result, str)
        self.assertIn("AAPL", result)
        self.assertIn("Post title", result)
        mock_reddit.assert_called_once_with("AAPL", "2025-01-01", "2025-01-15", ["Apple", "AAPL"])
        call_args = mock_get_cached.call_args[0]
        self.assertEqual(
            call_args[0],
            "reddit_company_social:AAPL:2025-01-01:2025-01-15:AAPL,Apple",
        )


def _fake_download_frame(ticker: str, multi_level: bool):
    """Inline frame shaped like yf.download(group_by="ticker") for one ticker."""
    import pandas as pd

    idx = pd.date_range("2025-01-01", periods=3, freq="D")
    fields = {
        "Open": [100.0, 101.0, 102.0],
        "High": [101.0, 102.0, 103.0],
        "Low": [99.0, 100.0, 101.0],
        "Close": [100.5, 101.5, 102.5],
        "Adj Close": [100.5, 101.5, 102.5],
        "Volume": [1000, 2000, 3000],
    }
    df = pd.DataFrame(fields, index=idx)
    if multi_level:
        df.columns = pd.MultiIndex.from_product([[ticker], df.columns])
    return df


def test_batch_quote_single_ticker_keeps_volume(monkeypatch) -> None:
    from data_layer.vendors import quote

    for multi_level in (True, False):
        frame = _fake_download_frame("AAPL", multi_level)
        monkeypatch.setattr(quote.yf, "download", lambda *a, _f=frame, **k: _f)
        result = quote._get_quotes_batch_yfinance(["AAPL"])
        q = result["AAPL"]
        assert q is not None, f"multi_level={multi_level}"
        assert q.current_price == 102.5
        assert q.volume == 3000, f"multi_level={multi_level}"


def test_batch_quote_with_range_single_ticker_keeps_volume(monkeypatch) -> None:
    from data_layer.vendors import quote

    for multi_level in (True, False):
        frame = _fake_download_frame("AAPL", multi_level)
        monkeypatch.setattr(quote.yf, "download", lambda *a, _f=frame, **k: _f)
        result = quote._get_quotes_batch_with_range_yfinance(["AAPL"], "1w")
        q = result["AAPL"]
        assert q is not None, f"multi_level={multi_level}"
        assert q.current_price == 102.5
        assert q.volume == 3000, f"multi_level={multi_level}"


def test_quote_one_bar_has_no_previous_close(monkeypatch) -> None:
    """One daily bar (or no regularMarketPreviousClose) must leave the day's change empty,
    not report a fake 0.00% flat day (T-186)."""
    from data_layer.vendors import quote

    one_bar = _fake_download_frame("NEWCO", multi_level=True).iloc[-1:]
    monkeypatch.setattr(quote.yf, "download", lambda *a, **k: one_bar)
    for q in (
        quote._get_quotes_batch_yfinance(["NEWCO"])["NEWCO"],
        quote._get_quotes_batch_with_range_yfinance(["NEWCO"], "1d")["NEWCO"],
    ):
        assert q is not None
        assert q.current_price == 102.5
        assert q.previous_close is None
        assert q.daily_change is None
        assert q.daily_change_percent is None

    q = quote._ticker_quote_from_yahooquery(
        "NEWCO", {"regularMarketPrice": 50.0, "regularMarketChangePercent": 0.0}, {}
    )
    assert q is not None
    assert q.current_price == 50.0
    assert q.previous_close is None
    assert q.daily_change is None
    assert q.daily_change_percent is None

    # A previous close alone is not a current price: no quote at all.
    assert quote._ticker_quote_from_yahooquery("NEWCO", {"regularMarketPreviousClose": 50.0}, {}) is None


def test_quote_two_bars_gives_real_change(monkeypatch) -> None:
    from data_layer.vendors import quote

    two_bars = _fake_download_frame("AAPL", multi_level=True).iloc[-2:]
    monkeypatch.setattr(quote.yf, "download", lambda *a, **k: two_bars)
    q = quote._get_quotes_batch_yfinance(["AAPL"])["AAPL"]
    assert q is not None
    assert q.current_price == 102.5
    assert q.previous_close == 101.5
    assert q.daily_change == 1.0
    assert q.daily_change_percent == round(1.0 / 101.5 * 100, 2)

    q = quote._ticker_quote_from_yahooquery(
        "AAPL", {"regularMarketPrice": 102.0, "regularMarketPreviousClose": 100.0}, {}
    )
    assert (q.previous_close, q.daily_change, q.daily_change_percent) == (100.0, 2.0, 2.0)


def _range_bars(n_last_year: int, n_this_year: int):
    """Daily closes that straddle New Year, so "ytd" must skip last year's bars."""
    import pandas as pd
    from datetime import datetime

    yr = datetime.now().year
    days = list(pd.date_range(end=f"{yr - 1}-12-31", periods=n_last_year, freq="D")) + list(
        pd.date_range(start=f"{yr}-01-02", periods=n_this_year, freq="D")
    )
    closes = [100.0 + 3.0 * i for i in range(len(days))]
    volumes = [1000 * (i + 1) for i in range(len(days))]
    return pd.DatetimeIndex(days), closes, volumes


def _patch_range_vendors(monkeypatch, ticker: str, idx, closes, volumes) -> None:
    import pandas as pd
    import yahooquery
    from data_layer.vendors import quote

    yf_frame = pd.DataFrame({"Close": closes, "Volume": volumes}, index=idx)
    yf_frame.columns = pd.MultiIndex.from_product([[ticker], yf_frame.columns])
    monkeypatch.setattr(quote.yf, "download", lambda *a, **k: yf_frame)

    # yahooquery's history() is indexed by (symbol, date) with lowercase columns.
    yq_frame = pd.DataFrame(
        {"close": closes, "volume": volumes},
        index=pd.MultiIndex.from_arrays([[ticker.lower()] * len(idx), idx], names=["symbol", "date"]),
    )

    class _FakeYQ:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            return yq_frame

    monkeypatch.setattr(yahooquery, "Ticker", _FakeYQ)


def test_range_yahooquery_matches_yfinance(monkeypatch) -> None:
    from data_layer.vendors import quote

    def both(range_):
        a = quote._get_quotes_batch_with_range_yfinance(["AAPL"], range_)["AAPL"]
        b = quote._get_quotes_batch_with_range_yahooquery(["AAPL"], range_)["AAPL"]
        assert a is not None and b is not None
        for field in ("current_price", "previous_close", "daily_change", "daily_change_percent", "volume"):
            assert getattr(a, field) == getattr(b, field), (range_, field)
        return a

    # 3 bars last year + 5 this year: closes 100, 103, ..., 121.
    idx, closes, volumes = _range_bars(3, 5)
    _patch_range_vendors(monkeypatch, "AAPL", idx, closes, volumes)
    q = both("1w")
    assert q.current_price == 121.0
    assert q.previous_close == closes[-6]  # offset 6 bars back
    assert q.volume == volumes[-1]
    q = both("ytd")
    assert q.previous_close == closes[3]  # first close of this year, not the first bar
    q = both("1mo")
    assert q.previous_close == closes[0]  # fewer bars than the offset: the first bar
    assert q.daily_change_percent == round((121.0 - 100.0) / 100.0 * 100, 2)

    # No bar from this year: "ytd" falls back to the first bar.
    idx, closes, volumes = _range_bars(4, 0)
    _patch_range_vendors(monkeypatch, "AAPL", idx, closes, volumes)
    assert both("ytd").previous_close == closes[0]

    # One bar: nothing to compare with, so no change at all (T-186).
    idx, closes, volumes = _range_bars(0, 1)
    _patch_range_vendors(monkeypatch, "AAPL", idx, closes, volumes)
    for range_ in ("1w", "ytd"):
        q = both(range_)
        assert q.current_price == closes[0]
        assert (q.previous_close, q.daily_change, q.daily_change_percent) == (None, None, None)


_MARKET_STATES = [
    ("REGULAR", "OPEN"),
    ("regular", "OPEN"),
    ("PRE", "PRE_MARKET"),
    ("POST", "AFTER_HOURS"),
    ("CLOSED", "CLOSED"),
    ("PREPRE", "UNKNOWN"),
    (None, "UNKNOWN"),
]


def test_market_status_from_market_state(monkeypatch) -> None:
    import pandas as pd
    from data_layer.vendors import quote

    hist = pd.DataFrame({"Close": [99.0, 100.0]}, index=pd.date_range("2025-01-01", periods=2))

    class _FakeTicker:
        def __init__(self, ticker, info):
            self.info = info
            self.fast_info = {"lastPrice": 101.0}

        def history(self, *a, **k):
            return hist

    for state, expected in _MARKET_STATES:
        info = {"marketState": state}
        monkeypatch.setattr(quote.yf, "Ticker", lambda t, _i=info, **k: _FakeTicker(t, _i))
        q = quote._get_quote_yfinance("AAPL")
        assert q is not None and q.market_status == expected, ("yfinance", state)

        price = {"regularMarketPrice": 101.0, "marketState": state}
        q = quote._ticker_quote_from_yahooquery("AAPL", price, {})
        assert q.market_status == expected, ("yahooquery", state)

    # yahooquery sometimes wraps the state as {"raw": ...}.
    q = quote._ticker_quote_from_yahooquery(
        "AAPL", {"regularMarketPrice": 101.0, "marketState": {"raw": "post"}}, {}
    )
    assert q.market_status == "AFTER_HOURS"
