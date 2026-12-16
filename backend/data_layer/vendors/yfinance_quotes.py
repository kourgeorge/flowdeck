from typing import Annotated, Any
from datetime import datetime
from dateutil.relativedelta import relativedelta

import yfinance_setup  # noqa: F401
import yfinance as yf
import pandas as pd
from yfinance.exceptions import YFDataException, YFInvalidPeriodError, YFTickerMissingError

from ai_engine.processing.numbers import to_finite_float
from .yf_session import close_orphaned_price_history_session, get_yf_session
from .quote import QuoteProviderUnavailable, _is_not_found_error


def _facade():
    import data_layer.vendors.y_finance as facade
    facade.yf = yf
    if get_yf_session is not _ORIGINAL_get_yf_session:
        facade.get_yf_session = get_yf_session
    if close_orphaned_price_history_session is not _ORIGINAL_close_orphaned_price_history_session:
        facade.close_orphaned_price_history_session = close_orphaned_price_history_session
    if pd is not _ORIGINAL_pd:
        facade.pd = pd
    return facade


def _history_or_empty(ticker_obj: Any, symbol: str, **history_kwargs):
    return _ORIGINAL_history_or_empty(ticker_obj, symbol, **history_kwargs)


def _check_chart_reachable(ticker_obj: Any) -> None:
    return _ORIGINAL_check_chart_reachable(ticker_obj)


def get_YFin_data_online(symbol: Annotated[str, "ticker symbol"], start_date: str, end_date: str):
    return _facade().get_YFin_data_online(symbol, start_date, end_date)


INDICATOR_DESCRIPTIONS = None
SUPPORTED_INDICATORS = None


def _load_indicator_exports():
    facade = _facade()
    global INDICATOR_DESCRIPTIONS, SUPPORTED_INDICATORS
    INDICATOR_DESCRIPTIONS = facade.INDICATOR_DESCRIPTIONS
    SUPPORTED_INDICATORS = facade.SUPPORTED_INDICATORS


def get_stock_stats_indicators_window(symbol: str, indicator: str, curr_date: str, look_back_days: int) -> str:
    facade = _facade()
    if _get_stock_stats_bulk is not _ORIGINAL_module_get_stock_stats_bulk:
        facade._get_stock_stats_bulk = _get_stock_stats_bulk
    return facade.get_stock_stats_indicators_window(symbol, indicator, curr_date, look_back_days)


def _load_ohlcv_frame(symbol: str):
    return _facade()._load_ohlcv_frame(symbol)


def _get_stock_stats_bulk(symbol: str, indicator: str, curr_date: str) -> dict:
    return _ORIGINAL_get_stock_stats_bulk(symbol, indicator, curr_date)


def get_stockstats_indicator(symbol: str, indicator: str, curr_date: str) -> str:
    return _facade().get_stockstats_indicator(symbol, indicator, curr_date)


def _round_or_none(val: Any, digits: int = 2):
    return _facade()._round_or_none(val, digits)


def get_historical_app_format(ticker: str, period: str = "6mo", interval: str = "1d") -> dict:
    facade = _facade()
    if _history_or_empty is not _ORIGINAL_module_history_or_empty:
        facade._history_or_empty = _history_or_empty
    if _check_chart_reachable is not _ORIGINAL_module_check_chart_reachable:
        facade._check_chart_reachable = _check_chart_reachable
    return facade.get_historical_app_format(ticker, period, interval)


_ORIGINAL_get_yf_session = get_yf_session
_ORIGINAL_close_orphaned_price_history_session = close_orphaned_price_history_session
_ORIGINAL_pd = pd
_ORIGINAL_module_get_stock_stats_bulk = _get_stock_stats_bulk
_ORIGINAL_module_history_or_empty = _history_or_empty
_ORIGINAL_module_check_chart_reachable = _check_chart_reachable
_load_indicator_exports()
_ORIGINAL_get_stock_stats_bulk = _facade()._get_stock_stats_bulk
_ORIGINAL_history_or_empty = _facade()._history_or_empty
_ORIGINAL_check_chart_reachable = _facade()._check_chart_reachable
