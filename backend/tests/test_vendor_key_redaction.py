"""Failed Alpha Vantage and FRED calls must not write the API key anywhere (T-527).

Both vendors take the key as a query value (Alpha Vantage ``apikey=``, FRED ``api_key=``).
requests puts the full URL into HTTPError ("500 Server Error: ... for url: <url>") and
ConnectionError ("Max retries exceeded with url: <path>") text, and that text used to reach
the server log through get_indicator's print, _route's "FAILED:" warning, the RuntimeError
_route raises and market_rates_service's logger.error.
"""

from __future__ import annotations

import logging
import traceback

import pytest
import requests

from data_layer.vendors import alpha_vantage_common, interface
from data_layer.vendors.alpha_vantage_indicator import get_indicator
from log_redaction import redact_secrets
from services import market_rates_service as mrs
from services.market_rates_service import MarketRatesService

AV_KEY = "AVFAKEKEY1234567"
FRED_KEY = "fredfakekey0123456789abcdef"


def _fake_get(mode):
    """A requests.get stand-in that fails the way the real one does, real URL included."""

    def fake_get(url, params=None, timeout=None):
        prepared = requests.Request("GET", url, params=params).prepare()
        if mode == "connection":
            raise requests.exceptions.ConnectionError(
                f"HTTPSConnectionPool(host='example.invalid', port=443): Max retries exceeded "
                f"with url: {prepared.path_url} (Caused by NewConnectionError('refused'))"
            )
        resp = requests.Response()
        resp.status_code = mode
        resp.reason = "Too Many Requests" if mode == 429 else "Internal Server Error"
        resp.url = prepared.url
        resp._content = b"{}"
        resp.request = prepared
        return resp

    return fake_get


def _assert_no_key(key, *texts):
    for text in texts:
        assert key not in text


def _exception_text(exc):
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))


FAILURES = [500, 429, "connection"]


def test_fake_failures_really_carry_the_key():
    """Guards the test itself: the unredacted requests errors do contain the key."""
    for mode in FAILURES:
        try:
            resp = _fake_get(mode)(alpha_vantage_common.API_BASE_URL, params={"apikey": AV_KEY})
            resp.raise_for_status()
        except requests.exceptions.RequestException as e:
            assert AV_KEY in str(e)
        else:
            pytest.fail("fake request did not fail")


@pytest.mark.parametrize("mode", FAILURES)
def test_alpha_vantage_indicator_failure_hides_key(monkeypatch, caplog, capsys, mode):
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", AV_KEY)
    monkeypatch.setattr(alpha_vantage_common.requests, "get", _fake_get(mode))
    caplog.set_level(logging.DEBUG)

    result = get_indicator("AAPL", "rsi", "2026-11-30", 30)

    assert result.startswith("Error retrieving rsi data")
    out = capsys.readouterr()
    _assert_no_key(AV_KEY, result, caplog.text, out.out, out.err)


@pytest.mark.parametrize("mode", FAILURES)
def test_alpha_vantage_indicator_via_route_hides_key(monkeypatch, caplog, capsys, mode):
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", AV_KEY)
    monkeypatch.setattr(alpha_vantage_common.requests, "get", _fake_get(mode))

    def yahoo_down(*args, **kwargs):
        raise RuntimeError("yahoo down")

    monkeypatch.setitem(interface.VENDOR_METHODS["get_indicators"], "yfinance", yahoo_down)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(RuntimeError) as excinfo:
        interface.get_indicators("AAPL", "rsi", "2026-11-30", 30)

    out = capsys.readouterr()
    _assert_no_key(AV_KEY, _exception_text(excinfo.value), caplog.text, out.out, out.err)


@pytest.mark.parametrize("mode", FAILURES)
def test_alpha_vantage_stock_via_route_hides_key(monkeypatch, caplog, capsys, mode):
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", AV_KEY)
    monkeypatch.setattr(alpha_vantage_common.requests, "get", _fake_get(mode))

    def yahoo_down(*args, **kwargs):
        raise RuntimeError("yahoo down")

    monkeypatch.setitem(interface.VENDOR_METHODS["get_ticker_data"], "yfinance", yahoo_down)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(RuntimeError) as excinfo:
        interface.get_ticker_data("AAPL", "2026-11-01", "2026-11-30")

    message = _exception_text(excinfo.value)
    assert "alpha_vantage" in message  # the failure is still reported, just without the key
    out = capsys.readouterr()
    _assert_no_key(AV_KEY, message, caplog.text, out.out, out.err)


@pytest.mark.parametrize("mode", FAILURES)
def test_alpha_vantage_request_error_is_not_chained_to_keyed_error(monkeypatch, mode):
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", AV_KEY)
    monkeypatch.setattr(alpha_vantage_common.requests, "get", _fake_get(mode))

    with pytest.raises(alpha_vantage_common.AlphaVantageError) as excinfo:
        alpha_vantage_common._make_api_request("RSI", {"symbol": "AAPL"})

    exc = excinfo.value
    assert exc.__cause__ is None and exc.__suppress_context__
    _assert_no_key(AV_KEY, str(exc), _exception_text(exc))
    if mode == 429:
        assert isinstance(exc, alpha_vantage_common.AlphaVantageRateLimitError)


def test_alpha_vantage_timeout_stays_a_timeout_without_the_key(monkeypatch):
    # test_vendor_request_timeouts expects requests.Timeout; the redacted error must still be one.
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", AV_KEY)

    def timed_out(url, params=None, timeout=None):
        prepared = requests.Request("GET", url, params=params).prepare()
        raise requests.Timeout(f"Read timed out. (url: {prepared.url})")

    monkeypatch.setattr(alpha_vantage_common.requests, "get", timed_out)

    with pytest.raises(requests.Timeout) as excinfo:
        alpha_vantage_common._make_api_request("RSI", {"symbol": "AAPL"})

    exc = excinfo.value
    assert isinstance(exc, alpha_vantage_common.AlphaVantageError)
    assert exc.__cause__ is None and exc.__suppress_context__
    _assert_no_key(AV_KEY, str(exc), _exception_text(exc))


@pytest.mark.parametrize("mode", FAILURES)
def test_fred_failure_hides_key(monkeypatch, caplog, capsys, mode):
    monkeypatch.setattr(mrs, "FRED_API_KEY", FRED_KEY)
    monkeypatch.setattr(mrs.requests, "get", _fake_get(mode))
    caplog.set_level(logging.DEBUG)

    assert MarketRatesService._fetch_fred_series("DGS10") is None

    assert "DGS10" in caplog.text
    out = capsys.readouterr()
    _assert_no_key(FRED_KEY, caplog.text, out.out, out.err)


def test_redact_secrets_blanks_key_style_query_values():
    text = (
        "for url: https://x.test/q?function=RSI&apikey=AAA111&symbol=IBM "
        "and /fred?series_id=DGS10&api_key=BBB222&file_type=json "
        "and /ws?token=CCC333 and ?Access_Key=DDD444"
    )
    redacted = redact_secrets(text)
    for value in ("AAA111", "BBB222", "CCC333", "DDD444"):
        assert value not in redacted
    assert "symbol=IBM" in redacted and "series_id=DGS10" in redacted


def test_redact_secrets_also_blanks_literal_values():
    assert "SECRETVALUE" not in redact_secrets("key was SECRETVALUE", "SECRETVALUE")
    # Short or empty values are ignored rather than blanking every matching character.
    assert redact_secrets("abc", "", "a") == "abc"
