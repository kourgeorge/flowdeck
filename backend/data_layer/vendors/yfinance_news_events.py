from typing import Annotated
from datetime import datetime

import yfinance_setup  # noqa: F401
import yfinance as yf

from ai_engine.processing.numbers import to_finite_float
from .yf_session import close_orphaned_price_history_session, get_yf_session
from .quote import _is_not_found_error


def _facade():
    import data_layer.vendors.y_finance as facade
    facade.yf = yf
    if get_yf_session is not _ORIGINAL_get_yf_session:
        facade.get_yf_session = get_yf_session
    if close_orphaned_price_history_session is not _ORIGINAL_close_orphaned_price_history_session:
        facade.close_orphaned_price_history_session = close_orphaned_price_history_session
    return facade


def _to_date(value):
    return _ORIGINAL_to_date(value)


def _calendar_earnings_event(calendar, today):
    return _ORIGINAL_calendar_earnings_event(calendar, today)


def get_future_events(ticker: str) -> dict:
    facade = _facade()
    if _to_date is not _ORIGINAL_module_to_date:
        facade._to_date = _to_date
    if _calendar_earnings_event is not _ORIGINAL_module_calendar_earnings_event:
        facade._calendar_earnings_event = _calendar_earnings_event
    return facade.get_future_events(ticker)


def get_yfinance_news(ticker: str, start_date: str, end_date: str) -> str:
    return _facade().get_yfinance_news(ticker, start_date, end_date)


def get_news_app_format(ticker: str, lookback_days: int = 7) -> dict:
    return _facade().get_news_app_format(ticker, lookback_days)


_ORIGINAL_get_yf_session = get_yf_session
_ORIGINAL_close_orphaned_price_history_session = close_orphaned_price_history_session
_ORIGINAL_module_to_date = _to_date
_ORIGINAL_module_calendar_earnings_event = _calendar_earnings_event
_ORIGINAL_to_date = _facade()._to_date
_ORIGINAL_calendar_earnings_event = _facade()._calendar_earnings_event
