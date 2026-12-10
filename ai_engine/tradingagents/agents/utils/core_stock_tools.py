from langchain_core.tools import tool
from typing import Annotated
import json

from ...datasources.info_service_client import (
    _is_outage,
    get_ticker_data as get_ticker_data_via_service,
    get_quote,
    require_info_service,
)

PRICE_HISTORY_OUTAGE_TEXT = (
    "Price history could not be loaded right now (data provider unavailable). "
    "This does not mean the stock has no price data; do not read it as no data or "
    "draw conclusions about price movement from this."
)


class PriceHistoryUnavailable(RuntimeError):
    """The backend answered 5xx (its 503 for a Yahoo outage, T-272) or could not be reached."""


def fetch_ticker_data(symbol: str, start_date: str, end_date: str) -> str:
    """OHLCV text from the backend; raises PriceHistoryUnavailable on an outage.

    Before T-272 a Yahoo outage came back as "No data found ..." with a 200, so agents and
    chat read it as "this stock has no price history". The backend now answers 503."""
    try:
        return get_ticker_data_via_service(symbol, start_date, end_date)
    except Exception as exc:
        if _is_outage(exc):
            raise PriceHistoryUnavailable(f"price history for {symbol.upper()}: {exc}") from exc
        raise


@tool
def get_ticker_data(
    symbol: Annotated[str, "ticker symbol of the company"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """
    Retrieve ticker price data (OHLCV) for a given ticker symbol.
    Requires INFO_SERVICE_URL (backend). Agents work only with the backend.
    Args:
        symbol (str): Ticker symbol of the company, e.g. AAPL, TSM
        start_date (str): Start date in yyyy-mm-dd format
        end_date (str): End date in yyyy-mm-dd format
    Returns:
        str: A formatted dataframe containing the ticker price data for the specified ticker symbol in the specified date range.
    """
    require_info_service()
    try:
        return fetch_ticker_data(symbol, start_date, end_date)
    except PriceHistoryUnavailable:
        return PRICE_HISTORY_OUTAGE_TEXT


@tool
def get_ticker_quote(
    symbol: Annotated[str, "ticker symbol of the company"],
) -> str:
    """
    Retrieve current ticker quote information for a ticker symbol.
    Requires INFO_SERVICE_URL (backend). Agents work only with the backend.
    Returns:
        str: JSON string with quote fields including current_price and last_update_time.
    """
    require_info_service()
    ticker = symbol.upper()
    quote = get_quote(ticker)
    if quote:
        return json.dumps(quote, default=str)
    return json.dumps({"ticker": ticker, "error": "No quote data available from info service"})
