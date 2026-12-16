from typing import Annotated, Any
from datetime import datetime

import yfinance_setup  # noqa: F401
import yfinance as yf
import pandas as pd
from yfinance.exceptions import YFDataException, YFInvalidPeriodError, YFTickerMissingError

from ai_engine.processing.numbers import to_finite_float
from .yf_session import close_orphaned_price_history_session, get_yf_session
from .quote import QuoteProviderUnavailable, _is_not_found_error


class FundamentalsProviderUnavailable(QuoteProviderUnavailable):
    """Yahoo could not be reached for fundamentals, statements or charts."""


def _provider_unavailable(what: str, ticker: str, exc: BaseException) -> FundamentalsProviderUnavailable:
    return _facade()._provider_unavailable(what, ticker, exc)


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


def _is_fund_like(info: dict) -> bool:
    if _ORIGINAL_is_fund_like is None:
        return _facade()._is_fund_like(info)
    return _ORIGINAL_is_fund_like(info)


def get_balance_sheet(ticker: str, freq: str = "quarterly", curr_date: str = None):
    return _facade().get_balance_sheet(ticker, freq, curr_date)


def get_cashflow(ticker: str, freq: str = "quarterly", curr_date: str = None):
    return _facade().get_cashflow(ticker, freq, curr_date)


def get_income_statement(ticker: str, freq: str = "quarterly", curr_date: str = None):
    return _facade().get_income_statement(ticker, freq, curr_date)


def get_fundamentals_core(ticker: str, curr_date: str = None) -> dict:
    return _facade().get_fundamentals_core(ticker, curr_date)


def get_fundamentals(ticker: str, curr_date: str = None):
    return _facade().get_fundamentals(ticker, curr_date)


def get_insider_transactions(ticker: str, curr_date: str = None):
    return _facade().get_insider_transactions(ticker, curr_date)


def get_insider_transactions_app_format(ticker: str, limit: int = 50) -> dict:
    return _facade().get_insider_transactions_app_format(ticker, limit)


def get_company_info(ticker: str) -> dict:
    return _facade().get_company_info(ticker)


def get_extended_info(ticker: str) -> dict:
    return _facade().get_extended_info(ticker)


def get_company_officers(ticker: str) -> dict:
    return _facade().get_company_officers(ticker)


def get_fund_info(ticker: str) -> dict:
    return _facade().get_fund_info(ticker)


def get_analyst_recommendations(ticker: str) -> dict:
    return _facade().get_analyst_recommendations(ticker)


def get_financial_statements(ticker: str, statement_type: str = "all", freq: str = "quarterly") -> dict:
    facade = _facade()
    global _ORIGINAL_is_fund_like
    if _ORIGINAL_is_fund_like is None:
        _ORIGINAL_is_fund_like = facade._is_fund_like
    if _is_fund_like is not _ORIGINAL_module_is_fund_like:
        facade._is_fund_like = _is_fund_like
    return facade.get_financial_statements(ticker, statement_type, freq)


def get_financial_charts(ticker: str, freq: str = "annual") -> dict:
    facade = _facade()
    global _ORIGINAL_is_fund_like
    if _ORIGINAL_is_fund_like is None:
        _ORIGINAL_is_fund_like = facade._is_fund_like
    if _is_fund_like is not _ORIGINAL_module_is_fund_like:
        facade._is_fund_like = _is_fund_like
    return facade.get_financial_charts(ticker, freq)

_ORIGINAL_is_fund_like = None
_ORIGINAL_get_yf_session = get_yf_session
_ORIGINAL_close_orphaned_price_history_session = close_orphaned_price_history_session
_ORIGINAL_pd = pd
_ORIGINAL_module_is_fund_like = _is_fund_like
