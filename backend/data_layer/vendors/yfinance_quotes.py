from typing import Annotated, Any, Optional
import math
from datetime import datetime
from dateutil.relativedelta import relativedelta

import yfinance_setup  # noqa: F401
import yfinance as yf
import pandas as pd
from yfinance.exceptions import YFDataException, YFInvalidPeriodError, YFTickerMissingError

from .yf_session import close_orphaned_price_history_session, get_yf_session
from .quote import QuoteProviderUnavailable, _is_not_found_error
from .yfinance_fundamentals import (
    FundamentalsProviderUnavailable,
    _provider_unavailable,
    _YahooEmptyError,
)

import sys

_ORIGINAL_get_yf_session = get_yf_session
_ORIGINAL_close_orphaned_price_history_session = close_orphaned_price_history_session


def _get_yf_session():
    facade = sys.modules.get(__package__ + ".y_finance")
    configured = getattr(facade, "get_yf_session", _ORIGINAL_get_yf_session)
    if configured is not _ORIGINAL_get_yf_session:
        return configured()
    return get_yf_session()


def _close_orphaned_price_history_session(ticker_obj):
    facade = sys.modules.get(__package__ + ".y_finance")
    configured = getattr(
        facade,
        "close_orphaned_price_history_session",
        _ORIGINAL_close_orphaned_price_history_session,
    )
    if configured is not _ORIGINAL_close_orphaned_price_history_session:
        return configured(ticker_obj)
    return close_orphaned_price_history_session(ticker_obj)
def _check_chart_reachable(ticker_obj: Any) -> None:
    """Raise unless Yahoo's chart endpoint answers for this symbol (any non-5xx, non-429 reply).

    Only called after history() said "possibly delisted", to tell a real empty answer from a
    request that failed inside yfinance (see get_YFin_data_online)."""
    from yfinance.const import _BASE_URL_

    symbol = str(getattr(ticker_obj, "ticker", "") or "").upper()
    response = ticker_obj._data.get(
        url=f"{_BASE_URL_}/v8/finance/chart/{symbol}", params={"range": "1d", "interval": "1d"}, timeout=10
    )
    status = getattr(response, "status_code", None)
    if response is None or status == 429 or (isinstance(status, int) and status >= 500):
        raise _YahooEmptyError(f"chart request for {symbol} answered HTTP {status}")
    if "Will be right back" in (getattr(response, "text", "") or ""):
        raise _YahooEmptyError(f"chart request for {symbol}: Yahoo Finance is down")

def _history_or_empty(ticker_obj: Any, symbol: str, **history_kwargs) -> pd.DataFrame:
    """ticker_obj.history(**history_kwargs), an empty frame for a truly empty range, or
    FundamentalsProviderUnavailable when Yahoo is down. Shared by every price-history
    caller so the next outage fix lands in all of them at once."""
    # raise_errors=True: by default yfinance 0.2.63 logs a failed chart request and hands
    # back an empty table, so a Yahoo outage came out as "No data found" / count 0, was
    # cached for 15 min and read as "no price history" / "no bars" (T-272, T-274).
    try:
        return ticker_obj.history(**history_kwargs, raise_errors=True)
    except (YFTickerMissingError, YFInvalidPeriodError) as e:
        # yfinance raises "possibly delisted" both for a real empty range and when Yahoo
        # was unreachable: its timezone lookup swallows the connection error and returns
        # None, and a 5xx JSON body also ends up here. Ask Yahoo once more to tell them apart.
        try:
            _check_chart_reachable(ticker_obj)
        except Exception as probe_exc:
            raise _provider_unavailable("price history", symbol, probe_exc) from e
        return pd.DataFrame()
    except Exception as e:
        if not _is_not_found_error(e):
            raise _provider_unavailable("price history", symbol, e) from e
        return pd.DataFrame()
    finally:
        _close_orphaned_price_history_session(ticker_obj)

def get_YFin_data_online(
    symbol: Annotated[str, "ticker symbol of the company"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
):

    datetime.strptime(start_date, "%Y-%m-%d")
    datetime.strptime(end_date, "%Y-%m-%d")

    # Create ticker object
    ticker = yf.Ticker(symbol.upper(), session=_get_yf_session())

    data = _history_or_empty(ticker, symbol, start=start_date, end=end_date)

    # Check if data is empty
    if data.empty:
        return (
            f"No data found for symbol '{symbol}' between {start_date} and {end_date}"
        )

    # Remove timezone info from index for cleaner output
    if data.index.tz is not None:
        data.index = data.index.tz_localize(None)

    # Round numerical values to 2 decimal places for cleaner display
    numeric_columns = ["Open", "High", "Low", "Close", "Adj Close"]
    for col in numeric_columns:
        if col in data.columns:
            data[col] = data[col].round(2)

    # Convert DataFrame to CSV string
    csv_string = data.to_csv()

    # Add header information
    header = f"# Stock data for {symbol.upper()} from {start_date} to {end_date}\n"
    header += f"# Total records: {len(data)}\n"
    header += f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"

    return header + csv_string

INDICATOR_DESCRIPTIONS = {
    # Moving Averages
    "close_50_sma": (
        "50 SMA: A medium-term trend indicator. "
        "Usage: Identify trend direction and serve as dynamic support/resistance. "
        "Tips: It lags price; combine with faster indicators for timely signals."
    ),
    "close_200_sma": (
        "200 SMA: A long-term trend benchmark. "
        "Usage: Confirm overall market trend and identify golden/death cross setups. "
        "Tips: It reacts slowly; best for strategic trend confirmation rather than frequent trading entries."
    ),
    "close_10_ema": (
        "10 EMA: A responsive short-term average. "
        "Usage: Capture quick shifts in momentum and potential entry points. "
        "Tips: Prone to noise in choppy markets; use alongside longer averages for filtering false signals."
    ),
    # MACD Related
    "macd": (
        "MACD: Computes momentum via differences of EMAs. "
        "Usage: Look for crossovers and divergence as signals of trend changes. "
        "Tips: Confirm with other indicators in low-volatility or sideways markets."
    ),
    "macds": (
        "MACD Signal: An EMA smoothing of the MACD line. "
        "Usage: Use crossovers with the MACD line to trigger trades. "
        "Tips: Should be part of a broader strategy to avoid false positives."
    ),
    "macdh": (
        "MACD Histogram: Shows the gap between the MACD line and its signal. "
        "Usage: Visualize momentum strength and spot divergence early. "
        "Tips: Can be volatile; complement with additional filters in fast-moving markets."
    ),
    # Momentum Indicators
    "rsi": (
        "RSI: Measures momentum to flag overbought/oversold conditions. "
        "Usage: Apply 70/30 thresholds and watch for divergence to signal reversals. "
        "Tips: In strong trends, RSI may remain extreme; always cross-check with trend analysis."
    ),
    # Volatility Indicators
    "boll": (
        "Bollinger Middle: A 20 SMA serving as the basis for Bollinger Bands. "
        "Usage: Acts as a dynamic benchmark for price movement. "
        "Tips: Combine with the upper and lower bands to effectively spot breakouts or reversals."
    ),
    "boll_ub": (
        "Bollinger Upper Band: Typically 2 standard deviations above the middle line. "
        "Usage: Signals potential overbought conditions and breakout zones. "
        "Tips: Confirm signals with other tools; prices may ride the band in strong trends."
    ),
    "boll_lb": (
        "Bollinger Lower Band: Typically 2 standard deviations below the middle line. "
        "Usage: Indicates potential oversold conditions. "
        "Tips: Use additional analysis to avoid false reversal signals."
    ),
    "atr": (
        "ATR: Averages true range to measure volatility. "
        "Usage: Set stop-loss levels and adjust position sizes based on current market volatility. "
        "Tips: It's a reactive measure, so use it as part of a broader risk management strategy."
    ),
    # Volume-Based Indicators
    "vwma": (
        "VWMA: A moving average weighted by volume. "
        "Usage: Confirm trends by integrating price action with volume data. "
        "Tips: Watch for skewed results from volume spikes; use in combination with other volume analyses."
    ),
    "mfi": (
        "MFI: The Money Flow Index is a momentum indicator that uses both price and volume to measure buying and selling pressure. "
        "Usage: Identify overbought (>80) or oversold (<20) conditions and confirm the strength of trends or reversals. "
        "Tips: Use alongside RSI or MACD to confirm signals; divergence between price and MFI can indicate potential reversals."
    ),
}

SUPPORTED_INDICATORS = tuple(INDICATOR_DESCRIPTIONS)

def get_stock_stats_indicators_window(
    symbol: Annotated[str, "ticker symbol of the company"],
    indicator: Annotated[str, "technical indicator to get the analysis and report of"],
    curr_date: Annotated[
        str, "The current trading date you are trading on, YYYY-mm-dd"
    ],
    look_back_days: Annotated[int, "how many days to look back"],
) -> str:


    if indicator not in INDICATOR_DESCRIPTIONS:
        raise ValueError(
            f"Indicator {indicator} is not supported. Please choose from: {list(INDICATOR_DESCRIPTIONS.keys())}"
        )

    end_date = curr_date
    curr_date_dt = datetime.strptime(curr_date, "%Y-%m-%d")
    before = curr_date_dt - relativedelta(days=look_back_days)

    # Optimized: Get stock data once and calculate indicators for all dates
    try:
        indicator_data = _get_stock_stats_bulk(symbol, indicator, curr_date)

        # Generate the date range we need
        current_dt = curr_date_dt
        date_values = []

        while current_dt >= before:
            date_str = current_dt.strftime('%Y-%m-%d')

            # Look up the indicator value for this date
            if date_str in indicator_data:
                indicator_value = indicator_data[date_str]
            else:
                indicator_value = "N/A: Not a trading day (weekend or holiday)"

            date_values.append((date_str, indicator_value))
            current_dt = current_dt - relativedelta(days=1)

        # Build the result string
        ind_string = ""
        for date_str, value in date_values:
            ind_string += f"{date_str}: {value}\n"

    except QuoteProviderUnavailable:
        # No prices could be loaded (T-281). The per-day path below downloads the same
        # history again for every day and turned each failure into "", so a Yahoo outage
        # came back as a well-formed RSI/MACD table with no numbers, cached for 15 min.
        # Raising lets _route try Alpha Vantage and the router answer 503.
        raise
    except Exception as e:
        print(f"Error getting bulk stockstats data: {e}")
        # The prices loaded but the bulk maths failed. The per-day path runs the same
        # stockstats maths on the same cached frame, so it rarely does better; kept only
        # as a last try, and a table with no values at all is refused below.
        ind_string = ""
        any_value = False
        curr_date_dt = datetime.strptime(curr_date, "%Y-%m-%d")
        while curr_date_dt >= before:
            indicator_value = get_stockstats_indicator(
                symbol, indicator, curr_date_dt.strftime("%Y-%m-%d")
            )
            if indicator_value and not indicator_value.startswith("N/A"):
                any_value = True
            ind_string += f"{curr_date_dt.strftime('%Y-%m-%d')}: {indicator_value}\n"
            curr_date_dt = curr_date_dt - relativedelta(days=1)
        if not any_value:
            raise RuntimeError(
                f"{indicator} could not be computed for {symbol.upper()}: {type(e).__name__}: {e}"
            ) from e

    result_str = (
        f"## {indicator} values from {before.strftime('%Y-%m-%d')} to {end_date}:\n\n"
        + ind_string
        + "\n\n"
        + INDICATOR_DESCRIPTIONS.get(indicator, "No description available.")
    )

    return result_str

def _load_ohlcv_frame(symbol: str):
    """Load ~15 years of daily prices for `symbol` as a stockstats frame with "Date" as YYYY-mm-dd.

    Shared by the bulk and per-day indicator paths so the download, the stale-cache fallback
    and the outage error live in one place: two copies used to drift, and the per-day copy's
    outage had to be told apart by matching its error text (T-281, T-310). Raises
    FundamentalsProviderUnavailable when nothing could be downloaded and nothing is cached.
    stockstats is imported here, not at module load, because only indicators need it."""
    import io

    from stockstats import wrap
    from services.data_cache import get_cached, get_cached_raw
    from config import DATA_CACHE_TTL_VENDOR_OHLCV

    cache_key = f"vendor_ohlcv:{symbol.upper()}"

    def _fetch_ohlcv() -> str:
        today_date = pd.Timestamp.today()
        end_date = today_date
        start_date = today_date - pd.DateOffset(years=15)
        start_str = start_date.strftime("%Y-%m-%d")
        end_str = end_date.strftime("%Y-%m-%d")
        try:
            downloaded = yf.download(
                symbol,
                start=start_str,
                end=end_str,
                multi_level_index=False,
                progress=False,
                auto_adjust=True,
                session=_get_yf_session(),
            ).reset_index()
            if downloaded.empty or "Date" not in downloaded.columns:
                raise ValueError("Empty or invalid download")
            downloaded["Date"] = pd.to_datetime(downloaded["Date"], errors="coerce")
            downloaded = downloaded.dropna(subset=["Date"])
            if downloaded.empty:
                raise ValueError("No valid rows after dropna")
            return downloaded.to_csv(index=False)
        except Exception as exc:
            fallback = get_cached_raw(cache_key)
            if fallback:
                return fallback
            raise _provider_unavailable("price history for indicators", symbol, exc) from exc

    csv_str = get_cached(cache_key, DATA_CACHE_TTL_VENDOR_OHLCV, _fetch_ohlcv)
    data = pd.read_csv(io.StringIO(csv_str))
    data["Date"] = pd.to_datetime(data["Date"], errors="coerce")
    data = data.dropna(subset=["Date"])
    df = wrap(data)
    df["Date"] = df["Date"].dt.strftime("%Y-%m-%d")
    return df

def _get_stock_stats_bulk(
    symbol: Annotated[str, "ticker symbol of the company"],
    indicator: Annotated[str, "technical indicator to calculate"],
    curr_date: Annotated[str, "current date for reference"]
) -> dict:
    """
    Optimized bulk calculation of stock stats indicators.
    Fetches data once (cached in SQLite) and calculates indicator for all available dates.
    Returns dict mapping date strings to indicator values.
    """
    df = _load_ohlcv_frame(symbol)

    # Calculate the indicator for all rows at once
    df[indicator]  # This triggers stockstats to calculate the indicator

    # Create a dictionary mapping date strings to indicator values
    result_dict = {}
    for _, row in df.iterrows():
        date_str = row["Date"]
        indicator_value = row[indicator]

        # Handle NaN/None values
        if pd.isna(indicator_value):
            result_dict[date_str] = "N/A"
        else:
            result_dict[date_str] = str(indicator_value)

    return result_dict

def get_stockstats_indicator(
    symbol: Annotated[str, "ticker symbol of the company"],
    indicator: Annotated[str, "technical indicator to get the analysis and report of"],
    curr_date: Annotated[
        str, "The current trading date you are trading on, YYYY-mm-dd"
    ],
) -> str:

    curr_date_dt = datetime.strptime(curr_date, "%Y-%m-%d")
    curr_date = curr_date_dt.strftime("%Y-%m-%d")

    try:
        df = _load_ohlcv_frame(symbol)
        df[indicator]  # trigger stockstats to calculate the indicator
        matching_rows = df[df["Date"].astype(str).str.startswith(curr_date)]
        if not matching_rows.empty:
            indicator_value = matching_rows[indicator].values[0]
        else:
            indicator_value = "N/A: Not a trading day (weekend or holiday)"
    except QuoteProviderUnavailable:
        # No prices could be downloaded or found in the cache. That is an outage, not a
        # blank day, so it must not become "" (T-281).
        raise
    except Exception as e:
        print(
            f"Error getting stockstats indicator data for indicator {indicator} on {curr_date}: {e}"
        )
        return ""

    return str(indicator_value)

def _round_or_none(val: Any, digits: int = 2) -> Optional[float]:
    """Round to a JSON-safe float, or None for missing/non-finite values.

    yfinance rows can carry NaN cells (partial/most-recent candle, halted or
    gap days). NaN/Infinity are valid Python floats but illegal JSON, and
    Starlette serializes responses with allow_nan=False -- an unsanitized NaN
    raises "Out of range float values are not JSON compliant" (HTTP 500).
    Note NaN is not None, so a plain `is not None` guard does not catch it.
    """
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, digits)

def get_historical_app_format(ticker: str, period: str = "6mo", interval: str = "1d") -> dict:
    """Fetch historical OHLCV from yfinance. App API shape: {ticker, period, interval, data, count}."""
    from datetime import date

    ticker = ticker.upper()
    intraday_intervals = ("1m", "2m", "5m", "15m", "30m", "60m")
    use_last_trading_day = period == "1d" and interval in intraday_intervals
    empty = {"ticker": ticker, "period": period, "interval": interval, "data": [], "count": 0}
    # yf.Ticker makes no network call, so it can be built before the guarded history call.
    ticker_obj = yf.Ticker(ticker, session=_get_yf_session())
    if use_last_trading_day:
        # Guessing "yesterday, or Friday on a Monday" asked for Saturday every Sunday and for
        # the holiday on the day after one (e.g. the Tuesday after Memorial Day), got no bars
        # and cached an empty 1D chart (T-289). Instead fetch a few sessions and keep the
        # latest one before today; today's partial session is left out on purpose.
        hist = _history_or_empty(ticker_obj, ticker, period="5d", interval=interval)
        if not hist.empty:
            # Bars are in exchange time, so .date() is the session date as the exchange sees it.
            session_dates = pd.Series([ts.date() for ts in hist.index], index=hist.index)
            today = date.today()
            earlier = session_dates[session_dates < today]
            if earlier.empty:
                return empty
            hist = hist[session_dates == earlier.max()]
    else:
        hist = _history_or_empty(ticker_obj, ticker, period=period, interval=interval)
    if hist.empty:
        return empty
    data = []
    for date_idx, row in hist.iterrows():
        d = date_idx
        if hasattr(d, "tz_localize") and d.tzinfo is not None:
            d = d.tz_localize(None)
        date_str = d.strftime("%Y-%m-%dT%H:%M:%S") if use_last_trading_day and hasattr(d, "strftime") else (d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d))
        adj_close = row.get("Adj Close") if "Adj Close" in row else row.get("Close")
        o = _round_or_none(row["Open"])
        h = _round_or_none(row["High"])
        low = _round_or_none(row["Low"])
        c = _round_or_none(row["Close"])
        # Skip rows with no usable OHLC (e.g. an empty/forming candle) rather
        # than emit an all-null point the chart would render as a gap anyway.
        if o is None and h is None and low is None and c is None:
            continue
        volume = row.get("Volume") if "Volume" in row else None
        data.append({
            "date": date_str,
            "timestamp": int(d.timestamp() * 1000) if hasattr(d, "timestamp") else None,
            "open": o,
            "high": h,
            "low": low,
            "close": c,
            "volume": int(volume) if volume is not None and pd.notna(volume) else None,
            "adj_close": _round_or_none(adj_close),
        })
    return {"ticker": ticker, "period": period, "interval": interval, "data": data, "count": len(data)}
