import os
import requests
import pandas as pd
import json
from io import StringIO
from typing import Union

from log_redaction import redact_secrets

API_BASE_URL = "https://www.alphavantage.co/query"

# (connect, read) seconds. Alpha Vantage is a fallback behind yfinance in
# interface._route; without a timeout a server that accepts the connection but
# never answers would hang the /api/data request (and its worker thread)
# forever instead of letting _route move on to the next vendor. A
# requests.Timeout is a plain Exception, which _route already treats as
# "this vendor failed, try the next one".
REQUEST_TIMEOUT = (5, 15)

def get_api_key() -> str:
    """Retrieve the API key for Alpha Vantage from environment variables."""
    api_key = os.getenv("ALPHA_VANTAGE_API_KEY")
    if not api_key:
        raise ValueError("ALPHA_VANTAGE_API_KEY environment variable is not set.")
    return api_key

class AlphaVantageError(Exception):
    """Alpha Vantage answered with a JSON message instead of data.

    It answers a paid-only endpoint ("premium endpoint"), a throttled call ("Note"), a bad
    symbol or key ("Error Message") with HTTP 200 and a small JSON body. _route treats any
    exception as "this vendor failed", so raising keeps the outage 503 and nothing is cached.
    """


class AlphaVantageRateLimitError(AlphaVantageError):
    """Exception raised when Alpha Vantage API rate limit is exceeded."""
    pass


class AlphaVantageTimeoutError(AlphaVantageError, requests.Timeout):
    """A timed-out call, re-raised with the key removed from its text.

    Also a requests.Timeout so callers (and test_vendor_request_timeouts) that tell a
    timeout apart from other failures still can after the T-527 redaction.
    """


# Keys Alpha Vantage uses for its "no data for you" replies.
_MESSAGE_KEYS = ("Information", "Note", "Error Message")

def _make_api_request(function_name: str, params: dict) -> Union[dict, str]:
    """Helper function to make API requests and handle responses.
    
    Raises:
        AlphaVantageRateLimitError: When API rate limit is exceeded
    """
    # Create a copy of params to avoid modifying the original
    api_params = params.copy()
    api_params.update({
        "function": function_name,
        "apikey": get_api_key(),
        "source": "trading_agents",
    })
    
    # Handle entitlement parameter if present in params or global variable
    current_entitlement = globals().get('_current_entitlement')
    entitlement = api_params.get("entitlement") or current_entitlement
    
    if entitlement:
        api_params["entitlement"] = entitlement
    elif "entitlement" in api_params:
        # Remove entitlement if it's None or empty
        api_params.pop("entitlement", None)
    
    # requests puts the full URL, apikey included, into HTTPError / ConnectionError text, and
    # that text reached the server logs via get_indicator's error line, _route's "FAILED:"
    # warning and the RuntimeError it raises (T-527). Re-raise with the key removed and
    # `from None` so the original (keyed) exception isn't printed as the chained cause.
    try:
        response = requests.get(API_BASE_URL, params=api_params, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        detail = redact_secrets(f"{type(e).__name__}: {e}", api_params["apikey"])
        if status == 429:
            raise AlphaVantageRateLimitError(
                f"Alpha Vantage {function_name} rate limited (HTTP 429): {detail}"
            ) from None
        if isinstance(e, requests.Timeout):
            raise AlphaVantageTimeoutError(
                f"Alpha Vantage {function_name} timed out: {detail}"
            ) from None
        raise AlphaVantageError(f"Alpha Vantage {function_name} request failed: {detail}") from None

    response_text = response.text
    
    # Check if response is JSON (error responses are typically JSON)
    try:
        response_json = json.loads(response_text)
    except json.JSONDecodeError:
        # Response is not JSON (likely CSV data), which is normal
        return response_text

    # Only "rate limit"/"api key" Information texts used to raise; TIME_SERIES_DAILY_ADJUSTED's
    # "This is a premium endpoint" Information came back as if it were CSV, and price history
    # served and cached it for 15 min during a Yahoo outage (T-438).
    if isinstance(response_json, dict):
        for key in _MESSAGE_KEYS:
            if key in response_json:
                message = str(response_json[key])
                lowered = message.lower()
                if key == "Note" or "rate limit" in lowered or "api key" in lowered:
                    raise AlphaVantageRateLimitError(f"Alpha Vantage rate limit exceeded: {message}")
                raise AlphaVantageError(f"Alpha Vantage {function_name} returned {key}: {message}")

    return response_text



def _filter_csv_by_date_range(csv_data: str, start_date: str, end_date: str) -> str:
    """
    Filter CSV data to include only rows within the specified date range.

    Args:
        csv_data: CSV string from Alpha Vantage API
        start_date: Start date in yyyy-mm-dd format
        end_date: End date in yyyy-mm-dd format

    Returns:
        Filtered CSV string
    """
    if not csv_data or csv_data.strip() == "":
        return csv_data

    try:
        # Parse CSV data
        df = pd.read_csv(StringIO(csv_data))

        # Assume the first column is the date column (timestamp)
        date_col = df.columns[0]
        df[date_col] = pd.to_datetime(df[date_col])

        # Filter by date range
        start_dt = pd.to_datetime(start_date)
        end_dt = pd.to_datetime(end_date)

        filtered_df = df[(df[date_col] >= start_dt) & (df[date_col] <= end_dt)]

        # Convert back to CSV string
        return filtered_df.to_csv(index=False)

    except Exception as e:
        # If filtering fails, return original data with a warning
        print(f"Warning: Failed to filter CSV data by date range: {e}")
        return csv_data
