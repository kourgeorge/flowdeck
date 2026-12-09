"""get_yf_session() must still build a curl_cffi session after dependency bumps.

curl-cffi was moved 0.11 -> 0.17 to clear PYSEC-2026-2431. yfinance and
yahooquery only set a floor on it, so a constructor change (e.g. the
`impersonate` or `timeout` keywords) would surface first at runtime on the
first market-data call. These tests build the session without any network.
"""

from curl_cffi import requests as curl_requests

from data_layer.vendors import yf_session


def test_get_yf_session_builds_and_reuses_a_curl_session(monkeypatch):
    monkeypatch.setattr(yf_session, "_session", None)
    session = yf_session.get_yf_session()
    try:
        assert isinstance(session, curl_requests.Session)
        assert yf_session.get_yf_session() is session
    finally:
        yf_session.close_yf_session()
    assert yf_session._session is None


def test_yfinance_accepts_the_shared_session(monkeypatch):
    import yfinance as yf

    monkeypatch.setattr(yf_session, "_session", None)
    session = yf_session.get_yf_session()
    try:
        # Constructing a Ticker does no network I/O; it only validates and
        # stores the session, which is where an incompatible curl_cffi
        # version would be rejected.
        yf.Ticker("AAPL", session=session)
    finally:
        yf_session.close_yf_session()
