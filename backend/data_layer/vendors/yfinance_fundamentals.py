from typing import Annotated, Any
from datetime import datetime

import yfinance_setup  # noqa: F401
import yfinance as yf
import pandas as pd
from yfinance.exceptions import YFDataException

from .yf_session import close_orphaned_price_history_session, get_yf_session
from .quote import QuoteProviderUnavailable, _is_not_found_error


class FundamentalsProviderUnavailable(QuoteProviderUnavailable):
    """Yahoo could not be reached for fundamentals, statements or charts."""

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
def _provider_unavailable(what: str, ticker: str, exc: BaseException) -> FundamentalsProviderUnavailable:
    return FundamentalsProviderUnavailable(f"{what} unavailable for {ticker.upper()}: {type(exc).__name__}: {exc}")

class _YahooEmptyError(Exception):
    """Yahoo answered 200 but with an error body and no result."""

def _quote_summary_module(ticker_obj: Any, module: str) -> dict:
    """Fetch one quoteSummary module straight through yfinance's YfData, which raises HTTPError.

    yfinance 0.2.63 swallows HTTP errors in Quote._fetch and Holders._fetch_and_parse and hands
    back an empty table, so a Yahoo 500 on `.recommendations` / `.insider_transactions` looked
    exactly like "no coverage" and got cached (T-271). We only call this once the table is
    empty, to tell "Yahoo answered with nothing" apart from "the request failed". Returns {}
    when Yahoo answered but the module is absent (a real empty answer)."""
    from yfinance.const import _BASE_URL_

    symbol = str(getattr(ticker_obj, "ticker", "") or "").upper()
    result = ticker_obj._data.get_raw_json(
        f"{_BASE_URL_}/v10/finance/quoteSummary/{symbol}",
        params={"modules": module, "corsDomain": "finance.yahoo.com", "formatted": "false", "symbol": symbol},
    )
    summary = (result or {}).get("quoteSummary") or {}
    results = summary.get("result") or []
    if not results:
        error = summary.get("error") or {}
        if "not found" in str(error.get("code", "")).lower():
            return {}
        raise _YahooEmptyError(f"quoteSummary {module} returned no result: {error or result!r}")
    return results[0].get(module) or {}

_FUND_LIKE_QUOTE_TYPES = frozenset({"ETF", "ETN", "INDEX", "MUTUALFUND", "FUND"})

def _is_fund_like(info: dict) -> bool:
    return (info or {}).get("quoteType", "").upper() in _FUND_LIKE_QUOTE_TYPES

def get_balance_sheet(
    ticker: Annotated[str, "ticker symbol of the company"],
    freq: Annotated[str, "frequency of data: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date (not used for yfinance)"] = None
):
    """Get balance sheet data from yfinance."""
    try:
        ticker_obj = yf.Ticker(ticker.upper(), session=_get_yf_session())

        if _is_fund_like(ticker_obj.info):
            return f"No balance sheet data found for symbol '{ticker}'"

        if freq.lower() == "quarterly":
            data = ticker_obj.quarterly_balance_sheet
        else:
            data = ticker_obj.balance_sheet

        if data.empty:
            return f"No balance sheet data found for symbol '{ticker}'"

        # Convert to CSV string for consistency with other functions
        csv_string = data.to_csv()

        # Add header information
        header = f"# Balance Sheet data for {ticker.upper()} ({freq})\n"
        header += f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"

        return header + csv_string

    except Exception as e:
        return f"Error retrieving balance sheet for {ticker}: {str(e)}"

def get_cashflow(
    ticker: Annotated[str, "ticker symbol of the company"],
    freq: Annotated[str, "frequency of data: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date (not used for yfinance)"] = None
):
    """Get cash flow data from yfinance."""
    try:
        ticker_obj = yf.Ticker(ticker.upper(), session=_get_yf_session())

        if _is_fund_like(ticker_obj.info):
            return f"No cash flow data found for symbol '{ticker}'"

        if freq.lower() == "quarterly":
            data = ticker_obj.quarterly_cashflow
        else:
            data = ticker_obj.cashflow

        if data.empty:
            return f"No cash flow data found for symbol '{ticker}'"

        # Convert to CSV string for consistency with other functions
        csv_string = data.to_csv()

        # Add header information
        header = f"# Cash Flow data for {ticker.upper()} ({freq})\n"
        header += f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"

        return header + csv_string

    except Exception as e:
        return f"Error retrieving cash flow for {ticker}: {str(e)}"

def get_income_statement(
    ticker: Annotated[str, "ticker symbol of the company"],
    freq: Annotated[str, "frequency of data: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date (not used for yfinance)"] = None
):
    """Get income statement data from yfinance."""
    try:
        ticker_obj = yf.Ticker(ticker.upper(), session=_get_yf_session())

        if _is_fund_like(ticker_obj.info):
            return f"No income statement data found for symbol '{ticker}'"

        if freq.lower() == "quarterly":
            data = ticker_obj.quarterly_income_stmt
        else:
            data = ticker_obj.income_stmt

        if data.empty:
            return f"No income statement data found for symbol '{ticker}'"

        # Convert to CSV string for consistency with other functions
        csv_string = data.to_csv()

        # Add header information
        header = f"# Income Statement data for {ticker.upper()} ({freq})\n"
        header += f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"

        return header + csv_string

    except Exception as e:
        return f"Error retrieving income statement for {ticker}: {str(e)}"

def get_fundamentals_core(
    ticker: Annotated[str, "ticker symbol of the company"],
    curr_date: Annotated[str, "current date (not used for yfinance)"] = None
) -> dict:
    """Get fundamental data (overview) from yfinance as a JSON dictionary."""

    try:
        ticker_obj = yf.Ticker(ticker.upper(), session=_get_yf_session())
        info = ticker_obj.info
    except Exception as e:
        # Yahoo's own 404 means the symbol is unknown, a real "no data". Anything else is
        # an outage and must not look like an empty ticker (T-211).
        if _is_not_found_error(e):
            return {}
        raise _provider_unavailable("fundamentals", ticker, e) from e

    try:
        if not info:
            return {}

        # Map yfinance info fields to frontend expected field names
        fundamentals_dict = {
            # Basic company info
            "QuoteType": info.get("quoteType"),
            "Symbol": info.get("symbol", ticker.upper()),
            "Name": info.get("longName") or info.get("shortName"),
            "Description": info.get("longBusinessSummary"),
            "Sector": info.get("sector"),
            "Industry": info.get("industry"),
            "Exchange": info.get("exchange"),
            "Currency": info.get("currency"),
            "Country": info.get("country"),

            # Valuation metrics
            "MarketCapitalization": info.get("marketCap"),
            "EnterpriseValue": info.get("enterpriseValue"),
            "TrailingPE": info.get("trailingPE"),
            "ForwardPE": info.get("forwardPE"),
            "PEGRatio": info.get("pegRatio"),
            "PriceToSalesRatioTTM": info.get("priceToSalesTrailing12Months"),
            "PriceToBookRatio": info.get("priceToBook"),
            "EVToRevenue": info.get("enterpriseToRevenue"),
            "EVToEBITDA": info.get("enterpriseToEbitda"),

            # Profitability
            "ProfitMargin": info.get("profitMargins"),
            "GrossProfitTTM": info.get("grossProfits"),
            "OperatingMarginTTM": info.get("operatingMargins"),
            "ReturnOnAssetsTTM": info.get("returnOnAssets"),
            "ReturnOnEquityTTM": info.get("returnOnEquity"),

            # Financial data
            "RevenueTTM": info.get("totalRevenue"),
            "RevenuePerShareTTM": info.get("revenuePerShare"),
            "EBITDA": info.get("ebitda"),
            "BookValue": info.get("bookValue"),

            # Earnings
            "EPS": info.get("trailingEps"),
            "DilutedEPSTTM": info.get("trailingEps"),

            # Growth
            "QuarterlyRevenueGrowthYOY": info.get("revenueQuarterlyGrowth"),
            "QuarterlyEarningsGrowthYOY": info.get("earningsQuarterlyGrowth"),

            # Dividends
            "DividendYield": info.get("dividendYield"),
            "DividendPerShare": info.get("dividendRate"),
            "DividendDate": info.get("dividendDate"),
            "ExDividendDate": info.get("exDividendDate"),

            # Market data
            "Beta": info.get("beta"),
            "52WeekHigh": info.get("fiftyTwoWeekHigh") or info.get("52WeekHigh"),
            "52WeekLow": info.get("fiftyTwoWeekLow") or info.get("52WeekLow"),
            "50DayMovingAverage": info.get("fiftyDayAverage") or info.get("50DayMovingAverage"),
            "200DayMovingAverage": info.get("twoHundredDayAverage") or info.get("200DayMovingAverage"),

            # Shares
            "SharesOutstanding": info.get("sharesOutstanding"),
            "SharesFloat": info.get("floatShares"),
            "PercentInsiders": info.get("heldPercentInsiders"),
            "PercentInstitutions": info.get("heldPercentInstitutions"),

            # Analyst data
            "AnalystTargetPrice": info.get("targetMeanPrice"),
            # Note: yfinance info doesn't provide breakdown of ratings, only overall recommendation
            # These fields are left as None - can be populated from recommendations DataFrame if needed
            "AnalystRatingStrongBuy": None,
            "AnalystRatingBuy": None,
            "AnalystRatingHold": None,
            "AnalystRatingSell": None,
            "AnalystRatingStrongSell": None,

            # Additional info
            "LatestQuarter": info.get("mostRecentQuarter"),
            "FiscalYearEnd": info.get("fiscalYearEnd"),
            "Address": info.get("address1") or info.get("address2"),
            "OfficialSite": info.get("website"),
            "CIK": info.get("cik"),
        }

        # Clean up None values and convert to proper types
        cleaned_dict = {}
        for key, value in fundamentals_dict.items():
            if value is not None:
                # Convert dates to strings if they're timestamps
                if isinstance(value, (int, float)) and key in ["DividendDate", "ExDividendDate", "LatestQuarter"]:
                    try:
                        from datetime import datetime
                        cleaned_dict[key] = datetime.fromtimestamp(value).strftime("%Y-%m-%d")
                    except (ValueError, OSError, OverflowError):
                        cleaned_dict[key] = value
                else:
                    cleaned_dict[key] = value

        return cleaned_dict

    except Exception as e:
        print(f"Error retrieving fundamentals core for {ticker}: {e}")
        return {}

def get_fundamentals(
    ticker: Annotated[str, "ticker symbol of the company"],
    curr_date: Annotated[str, "current date (not used for yfinance)"] = None
):
    """Get fundamental data (overview) from yfinance as a formatted string."""
    try:
        # Get JSON data from core function
        fundamentals_dict = get_fundamentals_core(ticker, curr_date)

        if not fundamentals_dict:
            return f"No fundamental data found for symbol '{ticker}'"

        # Build formatted output
        result = f"# Fundamental Data Overview for {ticker.upper()}\n"
        result += f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"

        # Company Information
        result += "## Company Information\n"
        result += f"Name: {fundamentals_dict.get('Name', 'N/A')}\n"
        result += f"Sector: {fundamentals_dict.get('Sector', 'N/A')}\n"
        result += f"Industry: {fundamentals_dict.get('Industry', 'N/A')}\n"
        if fundamentals_dict.get('Description'):
            result += f"\nBusiness Summary:\n{fundamentals_dict.get('Description', 'N/A')}\n\n"

        # Valuation Metrics
        result += "## Valuation Metrics\n"
        valuation_metrics = {
            'Market Cap': fundamentals_dict.get('MarketCapitalization'),
            'Enterprise Value': fundamentals_dict.get('EnterpriseValue'),
            'Trailing P/E': fundamentals_dict.get('TrailingPE'),
            'Forward P/E': fundamentals_dict.get('ForwardPE'),
            'PEG Ratio': fundamentals_dict.get('PEGRatio'),
            'Price to Sales (TTM)': fundamentals_dict.get('PriceToSalesRatioTTM'),
            'Price to Book': fundamentals_dict.get('PriceToBookRatio'),
            'Enterprise to Revenue': fundamentals_dict.get('EVToRevenue'),
            'Enterprise to EBITDA': fundamentals_dict.get('EVToEBITDA'),
        }
        for key, value in valuation_metrics.items():
            if value is not None:
                if isinstance(value, (int, float)):
                    if abs(value) >= 1e9:
                        result += f"{key}: ${value/1e9:.2f}B\n"
                    elif abs(value) >= 1e6:
                        result += f"{key}: ${value/1e6:.2f}M\n"
                    else:
                        result += f"{key}: {value:.2f}\n"
                else:
                    result += f"{key}: {value}\n"

        # Profitability Metrics
        result += "\n## Profitability Metrics\n"
        profitability_metrics = {
            'Profit Margins': fundamentals_dict.get('ProfitMargin'),
            'Gross Profit (TTM)': fundamentals_dict.get('GrossProfitTTM'),
            'Operating Margins': fundamentals_dict.get('OperatingMarginTTM'),
            'Return on Assets': fundamentals_dict.get('ReturnOnAssetsTTM'),
            'Return on Equity': fundamentals_dict.get('ReturnOnEquityTTM'),
        }
        for key, value in profitability_metrics.items():
            if value is not None:
                if isinstance(value, (int, float)):
                    if 'Margin' in key or 'Return' in key:
                        result += f"{key}: {value*100:.2f}%\n"
                    else:
                        if abs(value) >= 1e9:
                            result += f"{key}: ${value/1e9:.2f}B\n"
                        elif abs(value) >= 1e6:
                            result += f"{key}: ${value/1e6:.2f}M\n"
                        else:
                            result += f"{key}: ${value:.2f}\n"
                else:
                    result += f"{key}: {value}\n"

        # Growth Metrics
        result += "\n## Growth Metrics\n"
        growth_metrics = {
            'Revenue Growth (Quarterly YOY)': fundamentals_dict.get('QuarterlyRevenueGrowthYOY'),
            'Earnings Growth (Quarterly YOY)': fundamentals_dict.get('QuarterlyEarningsGrowthYOY'),
        }
        for key, value in growth_metrics.items():
            if value is not None:
                if isinstance(value, (int, float)):
                    result += f"{key}: {value*100:.2f}%\n"
                else:
                    result += f"{key}: {value}\n"

        # Financial Data
        result += "\n## Financial Data\n"
        financial_data = {
            'Total Revenue (TTM)': fundamentals_dict.get('RevenueTTM'),
            'EBITDA': fundamentals_dict.get('EBITDA'),
            'Book Value': fundamentals_dict.get('BookValue'),
            'Shares Outstanding': fundamentals_dict.get('SharesOutstanding'),
            'Float Shares': fundamentals_dict.get('SharesFloat'),
        }
        for key, value in financial_data.items():
            if value is not None:
                if isinstance(value, (int, float)):
                    if abs(value) >= 1e9:
                        result += f"{key}: ${value/1e9:.2f}B\n"
                    elif abs(value) >= 1e6:
                        result += f"{key}: ${value/1e6:.2f}M\n"
                    else:
                        result += f"{key}: {value:.2f}\n"
                else:
                    result += f"{key}: {value}\n"

        # Dividend Information
        result += "\n## Dividend Information\n"
        dividend_metrics = {
            'Dividend Yield': fundamentals_dict.get('DividendYield'),
            'Dividend per Share': fundamentals_dict.get('DividendPerShare'),
        }
        for key, value in dividend_metrics.items():
            if value is not None:
                if isinstance(value, (int, float)):
                    if key == 'Dividend Yield':
                        result += f"{key}: {value*100:.2f}%\n"
                    else:
                        result += f"{key}: ${value:.2f}\n"
                else:
                    result += f"{key}: {value}\n"

        return result

    except Exception as e:
        return f"Error retrieving fundamentals for {ticker}: {str(e)}"

def get_insider_transactions(
    ticker: Annotated[str, "ticker symbol of the company"],
    curr_date: Annotated[str, "current date (not used for yfinance)"] = None,
):
    """Get insider transactions data from yfinance (string format for agents)."""
    try:
        ticker_obj = yf.Ticker(ticker.upper(), session=_get_yf_session())
        data = ticker_obj.insider_transactions

        if data is None or data.empty:
            return f"No insider transactions data found for symbol '{ticker}'"

        csv_string = data.to_csv()
        header = f"# Insider Transactions data for {ticker.upper()}\n"
        header += f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        return header + csv_string

    except Exception as e:
        return f"Error retrieving insider transactions for {ticker}: {str(e)}"

def get_insider_transactions_app_format(ticker: str, limit: int = 50) -> dict:
    """Get insider transactions from yfinance. App API shape: {ticker, date, transactions, count}."""
    from typing import Any, Dict, List

    ticker = ticker.upper()
    curr_date = datetime.now().strftime("%Y-%m-%d")

    def _cell(row: Dict[str, Any], key: str) -> Any:
        val = row.get(key)
        if pd.isna(val):
            return None
        if hasattr(val, "isoformat"):
            try:
                return val.date().isoformat() if hasattr(val, "date") else val.isoformat()
            except Exception:
                return str(val)
        if hasattr(val, "item"):
            try:
                return val.item()
            except Exception:
                return str(val)
        return val

    try:
        ticker_obj = yf.Ticker(ticker, session=_get_yf_session())
        raw_df = ticker_obj.insider_transactions
        if raw_df is None or raw_df.empty:
            # yfinance also gives an empty table when Yahoo answered 500/429; ask again in a
            # way that raises, and reuse yfinance's own parser if this time there is data.
            module = _quote_summary_module(ticker_obj, "insiderTransactions")
            if module.get("transactions"):
                from yfinance.scrapers.holders import Holders

                holders = Holders(ticker_obj._data, ticker)
                holders._parse_insider_transactions(module)
                raw_df = holders._insider_transactions
    except Exception as e:
        # Returning an empty list here got cached for 15 min as "no insider activity" (T-264).
        if _is_not_found_error(e):
            return {"ticker": ticker, "date": curr_date, "transactions": [], "count": 0}
        raise _provider_unavailable("insider transactions", ticker, e) from e
    if raw_df is None or raw_df.empty:
        return {"ticker": ticker, "date": curr_date, "transactions": [], "count": 0}
    df = raw_df.copy()
    if "Start Date" in df.columns:
        df = df.sort_values(by="Start Date", ascending=False, na_position="last")
    if limit > 0:
        df = df.head(limit)
    transactions = []
    for row in df.to_dict(orient="records"):
        transactions.append({
            "insider": _cell(row, "Insider"),
            "position": _cell(row, "Position"),
            "transaction": _cell(row, "Transaction"),
            "start_date": _cell(row, "Start Date"),
            "shares": _cell(row, "Shares"),
            "value": _cell(row, "Value"),
            "ownership": _cell(row, "Ownership"),
            "url": _cell(row, "URL"),
            "text": _cell(row, "Text"),
        })
    return {"ticker": ticker, "date": curr_date, "transactions": transactions, "count": len(transactions)}

def get_company_info(ticker: str) -> dict:
    """Get company profile (name, sector, industry, etc.) from yfinance. Fallback when yahooquery fails."""
    ticker = ticker.upper()
    default = {
        "name": ticker,
        "sector": "N/A",
        "industry": "N/A",
        "exchange": "N/A",
        "country": "N/A",
        "website": "N/A",
        "quoteType": "INDEX" if ticker.startswith("^") else None,
    }
    try:
        t = yf.Ticker(ticker, session=_get_yf_session())
        info = t.info
    except Exception as e:
        # The N/A defaults are for a real answer without those fields. An outage returned
        # them too, and market.py cached "name = ticker, sector N/A" for 24h (T-275).
        if _is_not_found_error(e):
            return default
        raise _provider_unavailable("company profile", ticker, e) from e
    if not isinstance(info, dict):
        return default
    quote_type = info.get("quoteType")
    if quote_type is None and ticker.startswith("^"):
        quote_type = "INDEX"
    return {
        "name": info.get("longName") or info.get("shortName") or ticker,
        "sector": info.get("sector", "N/A"),
        "industry": info.get("industry", "N/A"),
        "exchange": info.get("exchange", "N/A"),
        "country": info.get("country", "N/A"),
        "website": info.get("website", "N/A"),
        "quoteType": quote_type,
    }

def get_extended_info(ticker: str) -> dict:
    """Get extended metrics (beta, market cap, margins, etc.) from yfinance."""
    ticker = ticker.upper()
    empty = {"beta": None, "market_cap": None, "revenue": None, "gross_margin": None, "dividend_yield": None,
             "trailing_eps": None, "forward_eps": None, "average_volume": None, "enterprise_value": None,
             "profit_margin": None, "operating_margin": None, "ebitda": None, "pe_ratio": None, "forward_pe": None}
    try:
        t = yf.Ticker(ticker, session=_get_yf_session())
        info = t.info
    except Exception as e:
        # Same as get_company_info: an outage cached as all-None metrics for 1h read as
        # "no market cap, no margins" on every page that used them (T-275).
        if _is_not_found_error(e):
            return empty
        raise _provider_unavailable("extended info", ticker, e) from e
    if not isinstance(info, dict):
        return empty
    try:
        hist = t.history(period="3mo")
        avg_volume = int(hist["Volume"].mean()) if not hist.empty and "Volume" in hist.columns else None
    except Exception:
        # Average volume is one optional field; the profile itself came back fine.
        avg_volume = None
    finally:
        _close_orphaned_price_history_session(t)
    return {
        "beta": info.get("beta"),
        "market_cap": info.get("marketCap"),
        "revenue": info.get("totalRevenue"),
        "gross_margin": info.get("grossMargins"),
        "dividend_yield": info.get("dividendYield"),
        "trailing_eps": info.get("trailingEps"),
        "forward_eps": info.get("forwardEps"),
        "average_volume": avg_volume,
        "enterprise_value": info.get("enterpriseValue"),
        "profit_margin": info.get("profitMargins"),
        "operating_margin": info.get("operatingMargins"),
        "ebitda": info.get("ebitda"),
        "pe_ratio": info.get("trailingPE"),
        "forward_pe": info.get("forwardPE"),
    }

def get_company_officers(ticker: str) -> dict:
    """Get company officers from yfinance. App API shape."""
    ticker = ticker.upper()
    empty = {"ticker": ticker, "officers": [], "count": 0}
    try:
        t = yf.Ticker(ticker, session=_get_yf_session())
        info = t.info
    except Exception as e:
        # An outage used to return "no officers", which market.py cached for 24h: the
        # officers box went empty and the Polymarket keyword model lost the current
        # executives for a day (T-279).
        if _is_not_found_error(e):
            return empty
        raise _provider_unavailable("company officers", ticker, e) from e
    if not isinstance(info, dict):
        return empty
    officers = []
    for officer in info.get("companyOfficers") or []:
        if not isinstance(officer, dict):
            continue
        name = officer.get("name")
        title = officer.get("title")
        if not name or not title:
            continue
        officers.append({
            "name": name,
            "title": title,
            "age": officer.get("age"),
            "year_born": officer.get("yearBorn"),
            "fiscal_year": officer.get("fiscalYear"),
            "total_pay": officer.get("totalPay"),
            "exercised_value": officer.get("exercisedValue"),
            "unexercised_value": officer.get("unexercisedValue"),
        })
    return {"ticker": ticker, "officers": officers, "count": len(officers)}

def get_fund_info(ticker: str) -> dict:
    """Get ETF/fund-specific data from yfinance."""
    ticker = ticker.upper()
    out = {"ticker": ticker, "totalAssets": None, "yield": None, "category": None, "fundInception": None,
           "expenseRatio": None, "description": None, "fund_overview": None, "top_holdings": None,
           "sector_weightings": None, "asset_classes": None}
    try:
        t = yf.Ticker(ticker, session=_get_yf_session())
        info = t.info
    except Exception as e:
        # Same as get_company_officers: an outage came back as an all-None fund box that
        # was cached for 24h, so ETF pages showed no AUM or expense ratio all day (T-279).
        if _is_not_found_error(e):
            return out
        raise _provider_unavailable("fund info", ticker, e) from e
    if not isinstance(info, dict):
        return out
    out["totalAssets"] = info.get("totalAssets")
    out["yield"] = info.get("yield")
    out["category"] = info.get("category")
    out["fundInception"] = info.get("fundInception")
    out["expenseRatio"] = info.get("expenseRatio")
    try:
        fd = t.funds_data
        if fd is not None:
            out["description"] = getattr(fd, "description", None)
            out["fund_overview"] = getattr(fd, "fund_overview", None)
            th = getattr(fd, "top_holdings", None)
            if th is not None and hasattr(th, "to_dict"):
                out["top_holdings"] = th.to_dict(orient="records")
            out["sector_weightings"] = getattr(fd, "sector_weightings", None)
            out["asset_classes"] = getattr(fd, "asset_classes", None)
    except Exception:
        # funds_data is the optional holdings part; plain stocks have none and the
        # info fields above are still a real answer.
        pass
    return out

def _no_analyst_coverage(ticker: str) -> dict:
    return {
        "ticker": ticker.upper(),
        "recommendation": None,
        "target_price": None,
        "breakdown": {},
        "total_analysts": 0,
        "latest_date": None,
        "financial_data": {},
        "price_targets": {},
    }

def get_analyst_recommendations(
    ticker: Annotated[str, "ticker symbol of the company"]
) -> dict:
    """Get analyst recommendations from yfinance.

    Args:
        ticker: Ticker symbol

    Returns:
        Dictionary containing recommendation summary and breakdown
    """
    try:
        ticker_obj = yf.Ticker(ticker.upper(), session=_get_yf_session())
        try:
            recommendations = ticker_obj.recommendations
        except YFDataException:
            # yfinance raises when the 200 answer has no "trend" key; our own fetch below
            # reads that as no coverage instead of an outage.
            recommendations = None

        if recommendations is None or recommendations.empty:
            # yfinance also gives an empty table when Yahoo answered 500/429 (T-271).
            trend = _quote_summary_module(ticker_obj, "recommendationTrend").get("trend") or []
            if not trend:
                return _no_analyst_coverage(ticker)
            recommendations = pd.DataFrame(trend)

        def _count_from_row(row: pd.Series, *keys: str) -> int:
            for key in keys:
                if key in row.index:
                    val = row[key]
                    if pd.notna(val):
                        try:
                            return int(val)
                        except Exception:
                            return 0
            return 0

        # Yahoo has two observed shapes:
        # 1) legacy columns: Strong Buy/Buy/Hold/Sell/Strong Sell with DatetimeIndex
        # 2) trend columns: period/strongBuy/buy/hold/sell/strongSell with integer index
        latest_date = None
        if "period" in recommendations.columns:
            rec_df = recommendations.copy()
            try:
                period_series = rec_df["period"].astype(str)
                zero_month_rows = rec_df[period_series == "0m"]
                latest_row = zero_month_rows.iloc[0] if not zero_month_rows.empty else rec_df.iloc[0]
            except Exception:
                latest_row = rec_df.iloc[0]
            # No explicit date in trend payload; keep None.
            latest_date = None
        else:
            if isinstance(recommendations.index, pd.DatetimeIndex):
                recommendations = recommendations.sort_index(ascending=False)
            latest_row = recommendations.iloc[0]
            latest_index = recommendations.index[0]
            if hasattr(latest_index, "strftime"):
                latest_date = latest_index.strftime("%Y-%m-%d")
            else:
                latest_date = str(latest_index)

        strong_buy = _count_from_row(latest_row, "Strong Buy", "strongBuy", "strong_buy")
        buy = _count_from_row(latest_row, "Buy", "buy")
        hold = _count_from_row(latest_row, "Hold", "hold")
        sell = _count_from_row(latest_row, "Sell", "sell")
        strong_sell = _count_from_row(latest_row, "Strong Sell", "strongSell", "strong_sell")

        breakdown = {
            "Strong Buy": strong_buy,
            "Buy": buy,
            "Hold": hold,
            "Sell": sell,
            "Strong Sell": strong_sell,
        }
        total = strong_buy + buy + hold + sell + strong_sell

        # Count Strong Buy with Buy and Strong Sell with Sell before picking a
        # winner. Picking the single biggest of five buckets let bullish votes
        # split across Strong Buy/Buy lose to Hold (e.g. 12/15/16/1/0 -> HOLD).
        groups = {
            "BUY": strong_buy + buy,
            "HOLD": hold,
            "SELL": sell + strong_sell,
        }
        recommendation = None
        if total > 0:
            max_count = max(groups.values())
            winners = [k for k, v in groups.items() if v == max_count]
            if len(winners) == 1:
                recommendation = winners[0]

        info = ticker_obj.info or {}
        # Only the mean is a "target price". Falling back to the high or low
        # target made the UI draw the high target as the "Mean" line.
        target_price = info.get('targetMeanPrice')

        # On a tie or with no counts, use Yahoo's own key; otherwise leave it
        # empty rather than guess.
        if recommendation is None:
            key = str(info.get("recommendationKey") or "").strip().lower()
            if key in ("strong_buy", "buy"):
                recommendation = "BUY"
            elif key in ("strong_sell", "sell"):
                recommendation = "SELL"
            elif key in ("hold",):
                recommendation = "HOLD"

        # Extract detailed financial data for price targets
        financial_data = {
            "currentPrice": info.get('currentPrice'),
            "targetLowPrice": info.get('targetLowPrice'),
            "targetMeanPrice": info.get('targetMeanPrice'),
            "targetHighPrice": info.get('targetHighPrice'),
            "targetMedianPrice": info.get('targetMedianPrice'),
            "numberOfAnalystOpinions": info.get('numberOfAnalystOpinions'),
        }

        # Also provide price_targets in alternative format for compatibility
        price_targets = {
            "current": info.get('currentPrice'),
            "low": info.get('targetLowPrice'),
            "average": info.get('targetMeanPrice'),
            "high": info.get('targetHighPrice'),
        }

        return {
            "ticker": ticker.upper(),
            "recommendation": recommendation,
            "target_price": float(target_price) if target_price is not None else None,
            "breakdown": breakdown,
            "total_analysts": total,
            "latest_date": latest_date,
            "financial_data": financial_data,
            "price_targets": price_targets,
        }

    except Exception as e:
        # This used to return "0 analysts, no price targets", which market.py cached for an
        # hour, so one Yahoo error read as "no analyst coverage" on the ticker page, in
        # valuation and in agents (T-264). Only Yahoo's own 404 is a real "no coverage".
        if _is_not_found_error(e):
            return _no_analyst_coverage(ticker)
        raise _provider_unavailable("analyst recommendations", ticker, e) from e

def get_financial_statements(
    ticker: str, statement_type: str = "all", freq: str = "quarterly"
) -> dict:
    """Fetch balance sheet, cashflow, income statement from yfinance. App API shape."""
    from typing import Any, Dict, List

    def _row_to_key(name: str) -> str:
        if not name or not isinstance(name, str):
            return ""
        parts = name.strip().split()
        if not parts:
            return ""
        return parts[0].lower() + "".join(p.capitalize() for p in parts[1:])

    def _dataframe_to_reports(df) -> List[Dict[str, Any]]:
        if df is None or df.empty:
            return []
        reports = []
        for col in df.columns:
            try:
                date_str = col.strftime("%Y-%m-%d") if hasattr(col, "strftime") else str(col)[:10]
            except Exception:
                date_str = str(col)[:10]
            report: Dict[str, Any] = {"fiscalDateEnding": date_str}
            for idx in df.index:
                key = _row_to_key(str(idx))
                if not key:
                    continue
                val = df.loc[idx, col]
                if val is None or (isinstance(val, float) and (val != val)):
                    report[key] = None
                else:
                    try:
                        report[key] = int(val) if isinstance(val, (int, float)) and float(val) == int(val) else float(val)
                    except (TypeError, ValueError):
                        report[key] = val
            reports.append(report)
        return reports

    ticker = ticker.upper()
    curr_date = datetime.now().strftime("%Y-%m-%d")
    result = {"ticker": ticker, "date": curr_date, "frequency": freq, "statements": {}}
    try:
        t = yf.Ticker(ticker, session=_get_yf_session())
        if _is_fund_like(t.info):
            bs_ann = bs_qtr = cf_ann = cf_qtr = inc_ann = inc_qtr = pd.DataFrame()
        else:
            bs_ann, bs_qtr = t.balance_sheet, t.quarterly_balance_sheet
            cf_ann, cf_qtr = t.cashflow, t.quarterly_cashflow
            inc_ann, inc_qtr = t.income_stmt, t.quarterly_income_stmt
    except Exception as e:
        # Only Yahoo's 404 (unknown symbol) is a real answer; an outage raises so it is
        # not cached for 24h as "error" statements (T-211).
        if not _is_not_found_error(e):
            raise _provider_unavailable("financial statements", ticker, e) from e
        for key in ["balance_sheet", "cashflow", "income_statement"]:
            if statement_type in ("all", key):
                result["statements"][key] = {"format": "error", "data": str(e)}
        return result

    # Only the asked-for frequency (T-318): returning both lists under one "frequency"
    # label let callers read the other list without knowing they had not asked for it.
    # "both" stays for the ticker page, whose Annual/Quarterly switch uses one request.
    f = freq.lower()

    def add_stmt(key: str, df_ann, df_qtr) -> None:
        if statement_type not in ("all", key):
            return
        data: Dict[str, Any] = {}
        if f in ("annual", "both"):
            data["annualReports"] = _dataframe_to_reports(df_ann)
        if f in ("quarterly", "both"):
            data["quarterlyReports"] = _dataframe_to_reports(df_qtr)
        result["statements"][key] = {"format": "json", "data": data}

    add_stmt("balance_sheet", bs_ann, bs_qtr)
    add_stmt("cashflow", cf_ann, cf_qtr)
    add_stmt("income_statement", inc_ann, inc_qtr)
    return result

def get_financial_charts(ticker: str, freq: str = "annual") -> dict:
    """Fetch chart-ready financial series from yfinance. App API shape."""
    from typing import Any, Dict, List, Optional

    def _find_row(df, *candidates: str):
        if df is None or df.empty:
            return None
        idx_str = [str(i).lower() for i in df.index]
        for c in candidates:
            c_lower = c.lower()
            for i, s in enumerate(idx_str):
                if c_lower in s:
                    return df.index[i]
        return None

    def _period_to_key(p: str) -> str:
        return p[:7] if len(p) >= 7 else p

    def _align_series_to_periods(periods: List[str], df, row_label) -> List[Optional[float]]:
        if df is None or df.empty or row_label is None or row_label not in df.index:
            return [None] * len(periods)
        row = df.loc[row_label]
        key_to_val = {}
        for col, v in row.items():
            try:
                pk = _period_to_key(col.strftime("%Y-%m-%d")[:7] if hasattr(col, "strftime") else str(col)[:10])
                key_to_val[pk] = float(v) if v is not None and not (isinstance(v, float) and (v != v)) else None
            except (TypeError, ValueError):
                pass
        return [key_to_val.get(_period_to_key(p)) for p in periods]

    def _periods_from_df(df) -> List[str]:
        if df is None or df.empty:
            return []
        out = []
        for c in df.columns:
            try:
                if hasattr(c, "strftime"):
                    out.append(c.strftime("%Y-%m-%d")[:7] if hasattr(c, "month") else c.strftime("%Y"))
                else:
                    out.append(str(c)[:10])
            except Exception:
                out.append(str(c))
        return out

    ticker = ticker.upper()
    empty_resp = {
        "ticker": ticker,
        "frequency": freq,
        "historical_financials": None,
        "shares_outstanding": None,
        "long_term_debt_vs_fcf": None,
        "retained_earnings": None,
        "total_cash_vs_long_term_debt": None,
        "accounts_receivable_vs_revenue": None,
        "dividend_sustainability": None,
        "performance_metrics": None,
    }
    try:
        t = yf.Ticker(ticker, session=_get_yf_session())
        if _is_fund_like(t.info):
            bs, cf, inc = pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
        elif freq.lower() == "quarterly":
            bs, cf, inc = t.quarterly_balance_sheet, t.quarterly_cashflow, t.quarterly_income_stmt
        else:
            bs, cf, inc = t.balance_sheet, t.cashflow, t.income_stmt
    except Exception as e:
        # Same 24h-cache trap as statements: an outage raises, only a 404 is "no data" (T-211).
        if not _is_not_found_error(e):
            raise _provider_unavailable("financial charts", ticker, e) from e
        return {**empty_resp, "error": str(e)}
    if inc.empty and bs.empty and cf.empty:
        return {**empty_resp, "error": "No financial statement data"}
    periods = _periods_from_df(inc) if not inc.empty else _periods_from_df(bs) if not bs.empty else _periods_from_df(cf)
    if not periods:
        return {**empty_resp, "error": "No periods"}
    rev_row = _find_row(inc, "Total Revenue", "Operating Revenue", "Revenue")
    op_inc_row = _find_row(inc, "Total Operating Income As Reported", "Operating Income", "EBIT")
    eps_row = _find_row(inc, "Diluted EPS", "Basic EPS")
    revenue = _align_series_to_periods(periods, inc, rev_row) if rev_row else [None] * len(periods)
    operating_income = _align_series_to_periods(periods, inc, op_inc_row) if op_inc_row else [None] * len(periods)
    eps = _align_series_to_periods(periods, inc, eps_row) if eps_row else [None] * len(periods)
    historical_financials = {"periods": periods, "revenue": revenue, "operating_income": operating_income, "eps": eps}
    shares_row = _find_row(bs, "Ordinary Shares Number", "Share Issued", "Common Stock Shares Outstanding")
    if not shares_row and not inc.empty:
        shares_row = _find_row(inc, "Diluted Average Shares", "Basic Average Shares")
    shares_vals = _align_series_to_periods(periods, bs, shares_row) if shares_row and bs is not None and not bs.empty else (_align_series_to_periods(periods, inc, shares_row) if shares_row and inc is not None and not inc.empty else [None] * len(periods))
    shares_outstanding = {"periods": periods, "values": shares_vals}
    ltd_row = _find_row(bs, "Long Term Debt And Capital Lease Obligation", "Long Term Debt", "Total Debt")
    fcf_row = _find_row(cf, "Free Cash Flow")
    ltd_vals = _align_series_to_periods(periods, bs, ltd_row) if ltd_row else [None] * len(periods)
    fcf_vals = _align_series_to_periods(periods, cf, fcf_row) if fcf_row else [None] * len(periods)
    long_term_debt_vs_fcf = {"periods": periods, "long_term_debt": ltd_vals, "free_cash_flow": fcf_vals}
    re_row = _find_row(bs, "Retained Earnings")
    re_vals = _align_series_to_periods(periods, bs, re_row) if re_row else [None] * len(periods)
    retained_earnings = {"periods": periods, "values": re_vals}
    cash_row = _find_row(bs, "Cash And Cash Equivalents", "Cash Cash Equivalents And Short Term Investments")
    cash_vals = _align_series_to_periods(periods, bs, cash_row) if cash_row else [None] * len(periods)
    total_cash_vs_long_term_debt = {"periods": periods, "total_cash": cash_vals, "long_term_debt": ltd_vals}
    ar_row = _find_row(bs, "Accounts Receivable", "Receivables", "Current Net Receivables")
    ar_vals = _align_series_to_periods(periods, bs, ar_row) if ar_row else [None] * len(periods)
    rev_vals = _align_series_to_periods(periods, inc, rev_row) if rev_row else [None] * len(periods)
    accounts_receivable_vs_revenue = {"periods": periods, "accounts_receivable": ar_vals, "revenue": rev_vals}
    div_row = _find_row(cf, "Cash Dividends Paid", "Common Stock Dividend Paid", "Dividend Payout")
    div_vals = _align_series_to_periods(periods, cf, div_row) if div_row else [None] * len(periods)
    dividend_sustainability = {"periods": periods, "dividends_paid": div_vals, "free_cash_flow": fcf_vals}
    gross_row = _find_row(inc, "Gross Profit")
    pretax_row = _find_row(inc, "Pretax Income", "Tax Provision")
    net_income_row = _find_row(inc, "Net Income Common Stockholders", "Net Income From Continuing Operation Net Minority Interest", "Net Income")
    gross_vals = _align_series_to_periods(periods, inc, gross_row) if gross_row else [None] * len(periods)
    pretax_vals = _align_series_to_periods(periods, inc, pretax_row) if pretax_row else [None] * len(periods)
    invested_row = _find_row(bs, "Invested Capital", "Total Capitalization")
    invested_vals = _align_series_to_periods(periods, bs, invested_row) if invested_row else [None] * len(periods)
    ni_vals = _align_series_to_periods(periods, inc, net_income_row) if net_income_row else [None] * len(periods)
    gross_pct = [round(100 * g / r, 2) if r and g and r != 0 else None for g, r in zip(gross_vals, rev_vals)]
    pretax_pct = [round(100 * p / r, 2) if r and p and r != 0 else None for p, r in zip(pretax_vals, rev_vals)]
    roic_pct = [round(100 * ni / inv, 2) if inv and ni and inv != 0 else None for ni, inv in zip(ni_vals, invested_vals)]
    performance_metrics = {"periods": periods, "gross_margin_pct": gross_pct, "pretax_margin_pct": pretax_pct, "roic_pct": roic_pct}
    return {
        "ticker": ticker,
        "frequency": freq,
        "historical_financials": historical_financials,
        "shares_outstanding": shares_outstanding,
        "long_term_debt_vs_fcf": long_term_debt_vs_fcf,
        "retained_earnings": retained_earnings,
        "total_cash_vs_long_term_debt": total_cash_vs_long_term_debt,
        "accounts_receivable_vs_revenue": accounts_receivable_vs_revenue,
        "dividend_sustainability": dividend_sustainability,
        "performance_metrics": performance_metrics,
    }
