"""The vendor router only holds methods its public functions actually route (T-277).

Six never-routed entries (fundamentals, statements, company news, insider transactions) used
to sit in VENDOR_METHODS, backed by old vendor functions that still read an outage as "no
data". Readers took them for the live path, which goes through market.py and the gateway."""

import importlib

import pytest

from data_layer.vendors import interface

PUBLIC_CALLS = {
    "get_ticker_data": ("AAPL", "2026-01-01", "2026-01-07"),
    "get_indicators": ("AAPL", "rsi", "2026-01-07"),
    "get_global_news": ("2026-01-07",),
    "get_insider_sentiment": ("AAPL", "2026-01-07"),
}


def _routed_methods(monkeypatch):
    seen = set()
    monkeypatch.setattr(interface, "_route", lambda method, *_a, **_k: seen.add(method))
    for name, args in PUBLIC_CALLS.items():
        getattr(interface, name)(*args)
    return seen


def test_vendor_methods_are_exactly_the_routed_ones(monkeypatch):
    assert set(interface.VENDOR_METHODS) == _routed_methods(monkeypatch)


def test_categories_list_only_routed_methods(monkeypatch):
    listed = {tool for info in interface.TOOLS_CATEGORIES.values() for tool in info["tools"]}
    assert listed == _routed_methods(monkeypatch)
    assert all(info["tools"] for info in interface.TOOLS_CATEGORIES.values())


@pytest.mark.parametrize(
    "module, name",
    [
        ("yfinance_fundamentals", "get_balance_sheet"),
        ("yfinance_fundamentals", "get_cashflow"),
        ("yfinance_fundamentals", "get_income_statement"),
        ("yfinance_fundamentals", "get_insider_transactions"),
        ("yfinance_fundamentals", "get_fundamentals"),
        ("y_finance", "get_fundamentals"),
        ("yfinance_news_events", "get_yfinance_news"),
        ("y_finance", "get_balance_sheet"),
        ("y_finance", "get_yfinance_news"),
        ("openai", "get_stock_news_openai"),
        ("openai", "get_fundamentals_openai"),
        ("google", "get_google_news"),
        ("alpha_vantage", "get_news"),
        ("alpha_vantage", "get_fundamentals"),
        ("alpha_vantage_common", "format_datetime_for_api"),
    ],
)
def test_dead_vendor_functions_are_gone(module, name):
    assert not hasattr(importlib.import_module(f"data_layer.vendors.{module}"), name)


@pytest.mark.parametrize("module", ["alpha_vantage_fundamentals", "alpha_vantage_news"])
def test_dead_alpha_vantage_modules_are_gone(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(f"data_layer.vendors.{module}")


def test_no_data_vendor_category_for_fundamentals():
    from data_layer.vendors import config as vendor_config
    from ai_engine.tradingagents import default_config

    assert "fundamental_data" not in vendor_config.get_config()["data_vendors"]
    assert "fundamental_data" not in default_config.DEFAULT_CONFIG["data_vendors"]
