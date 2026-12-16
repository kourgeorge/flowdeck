"""Compatibility facade for the split Yahoo Finance vendor modules."""
from typing import Annotated, Any, Optional
import math
from datetime import datetime
from dateutil.relativedelta import relativedelta

import yfinance_setup  # noqa: F401
import yfinance as yf
import pandas as pd
from yfinance.exceptions import YFDataException, YFInvalidPeriodError, YFTickerMissingError

from ai_engine.processing.numbers import to_finite_float
from .yf_session import close_orphaned_price_history_session, get_yf_session
from .quote import QuoteProviderUnavailable, _is_not_found_error
from .yfinance_quotes import (
    INDICATOR_DESCRIPTIONS,
    SUPPORTED_INDICATORS,
    _check_chart_reachable,
    _get_stock_stats_bulk,
    _history_or_empty,
    _load_ohlcv_frame,
    _round_or_none,
    get_YFin_data_online,
    get_historical_app_format,
    get_stock_stats_indicators_window,
    get_stockstats_indicator,
)
from .yfinance_fundamentals import (
    _FUND_LIKE_QUOTE_TYPES,
    _YahooEmptyError,
    _is_fund_like,
    _no_analyst_coverage,
    _provider_unavailable,
    _quote_summary_module,
    get_analyst_recommendations,
    get_balance_sheet,
    get_cashflow,
    get_company_info,
    get_company_officers,
    get_extended_info,
    get_financial_charts,
    get_financial_statements,
    get_fund_info,
    get_fundamentals,
    get_fundamentals_core,
    get_income_statement,
    get_insider_transactions,
    get_insider_transactions_app_format,
    FundamentalsProviderUnavailable,
)
from .yfinance_news_events import (
    _calendar_earnings_event,
    _to_date,
    get_future_events,
    get_news_app_format,
    get_yfinance_news,
)

from . import yfinance_fundamentals as _fundamentals_module
from . import yfinance_news_events as _news_events_module
from . import yfinance_quotes as _quotes_module


def _call_with_legacy_overrides(module, names, function, *args, **kwargs):
    saved = {}
    try:
        for name, original in names:
            value = globals()[name]
            if value is not original:
                saved[name] = getattr(module, name)
                setattr(module, name, value)
        return function(*args, **kwargs)
    finally:
        for name, value in saved.items():
            setattr(module, name, value)


_ORIGINAL_get_stock_stats_bulk = _get_stock_stats_bulk
_ORIGINAL_history_or_empty = _history_or_empty
_ORIGINAL_check_chart_reachable = _check_chart_reachable
_ORIGINAL_is_fund_like = _is_fund_like
_ORIGINAL_to_date = _to_date
_ORIGINAL_calendar_earnings_event = _calendar_earnings_event


def get_YFin_data_online(
    symbol: Annotated[str, "ticker symbol of the company"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
):
    return _call_with_legacy_overrides(
        _quotes_module,
        (("_history_or_empty", _ORIGINAL_history_or_empty),),
        _quotes_module.get_YFin_data_online,
        symbol,
        start_date,
        end_date,
    )


def get_stock_stats_indicators_window(
    symbol: str, indicator: str, curr_date: str, look_back_days: int
) -> str:
    return _call_with_legacy_overrides(
        _quotes_module,
        (("_get_stock_stats_bulk", _ORIGINAL_get_stock_stats_bulk),),
        _quotes_module.get_stock_stats_indicators_window,
        symbol,
        indicator,
        curr_date,
        look_back_days,
    )


def get_historical_app_format(ticker: str, period: str = "6mo", interval: str = "1d") -> dict:
    return _call_with_legacy_overrides(
        _quotes_module,
        (
            ("_history_or_empty", _ORIGINAL_history_or_empty),
            ("_check_chart_reachable", _ORIGINAL_check_chart_reachable),
        ),
        _quotes_module.get_historical_app_format,
        ticker,
        period,
        interval,
    )


def get_financial_statements(
    ticker: str, statement_type: str = "all", freq: str = "quarterly"
) -> dict:
    return _call_with_legacy_overrides(
        _fundamentals_module,
        (("_is_fund_like", _ORIGINAL_is_fund_like),),
        _fundamentals_module.get_financial_statements,
        ticker,
        statement_type,
        freq,
    )


def get_financial_charts(ticker: str, freq: str = "annual") -> dict:
    return _call_with_legacy_overrides(
        _fundamentals_module,
        (("_is_fund_like", _ORIGINAL_is_fund_like),),
        _fundamentals_module.get_financial_charts,
        ticker,
        freq,
    )


def get_future_events(ticker: str) -> dict:
    return _call_with_legacy_overrides(
        _news_events_module,
        (
            ("_to_date", _ORIGINAL_to_date),
            ("_calendar_earnings_event", _ORIGINAL_calendar_earnings_event),
        ),
        _news_events_module.get_future_events,
        ticker,
    )
