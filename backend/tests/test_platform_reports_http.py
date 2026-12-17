"""get_platform_reports outside the backend: the HTTP fallback must log in and not
read a failed request as "no reports" (T-564)."""

import requests

from ai_engine.agent.tools import platform_reports as pr
from ai_engine.tradingagents.datasources import info_service_client as isc


class _FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": "application/json"}
        self.text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self._body


def _setup(monkeypatch, status, body, key="user-key-123"):
    def no_gateway():
        raise RuntimeError("data gateway not initialised")

    monkeypatch.setattr(pr, "backend_gateway", no_gateway)
    monkeypatch.setenv("INFO_SERVICE_URL", "http://flowdeck.test")
    if key is None:
        monkeypatch.delenv("FLOWDECK_API_KEY", raising=False)
    else:
        monkeypatch.setenv("FLOWDECK_API_KEY", key)
    calls = []

    def fake_get(url, params=None, timeout=None, headers=None):
        calls.append({"url": url, "params": params, "headers": headers or {}})
        return _FakeResponse(status, body)

    monkeypatch.setattr(isc.requests, "get", fake_get)
    return calls


def test_request_carries_bearer_key(monkeypatch):
    calls = _setup(monkeypatch, 200, {"report_run_id": None, "report_date": None, "reports": {}})
    pr._fetch_platform_reports("aapl")
    assert calls, "expected an HTTP call"
    assert calls[0]["url"] == "http://flowdeck.test/api/data/reports/AAPL"
    assert calls[0]["headers"].get("Authorization") == "Bearer user-key-123"


def test_401_says_couldnt_be_loaded(monkeypatch):
    _setup(monkeypatch, 401, {"detail": "Not authenticated"}, key=None)
    out = pr._fetch_platform_reports("AAPL")
    assert out != pr._NO_REPORTS_MSG.format(ticker="AAPL")
    assert "No AI analysis reports found" not in out
    assert "couldn't be loaded" in out
    assert "FLOWDECK_API_KEY" in out


def test_500_on_dated_lookup_says_couldnt_be_loaded(monkeypatch):
    _setup(monkeypatch, 503, {"detail": "down"})
    out = pr._fetch_platform_reports("AAPL", date="2026-01-15")
    assert "couldn't be loaded" in out
    assert "No reports found" not in out


def test_historical_dates_401_says_couldnt_be_loaded(monkeypatch):
    _setup(monkeypatch, 401, {"detail": "Not authenticated"}, key=None)
    out = pr._fetch_historical_dates("AAPL")
    assert "couldn't be loaded" in out
    assert "No historical reports" not in out


def test_network_error_says_couldnt_be_loaded(monkeypatch):
    _setup(monkeypatch, 200, {})

    def boom(*a, **k):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(isc.requests, "get", boom)
    out = pr._fetch_platform_reports("AAPL")
    assert "couldn't be loaded" in out


def test_200_empty_gives_no_reports_message(monkeypatch):
    _setup(monkeypatch, 200, {"report_run_id": None, "report_date": None, "reports": {}, "share_url": None})
    out = pr._fetch_platform_reports("AAPL")
    assert out == pr._NO_REPORTS_MSG.format(ticker="AAPL")


def test_200_with_reports_works(monkeypatch):
    body = {
        "report_run_id": 42,
        "report_date": "2026-12-01",
        "reports": {
            "investment_plan": {"content": "Buy the dip.", "recommendation": "BUY", "confidence": 0.8},
            "technical_report": {"content": "Uptrend.", "score": 4, "summary": "Trend is up."},
        },
    }
    _setup(monkeypatch, 200, body)
    out = pr._fetch_platform_reports("AAPL")
    assert "FlowDeck AI Analysis Summary for AAPL" in out
    assert "2026-12-01" in out
    assert "BUY" in out
    assert "Score: 4/5" in out

    full = pr._fetch_platform_reports("AAPL", report_type="technical")
    assert "Uptrend." in full


def test_key_not_leaked_in_message(monkeypatch):
    _setup(monkeypatch, 403, {"detail": "forbidden"}, key="secret-key-xyz")
    out = pr._fetch_platform_reports("AAPL")
    assert "secret-key-xyz" not in out
    assert "HTTP 403" in out


def _setup_by_path(monkeypatch, reports_resp, dates_resp, key="user-key-123"):
    """Like _setup, but the reports and dates endpoints answer differently."""
    calls = _setup(monkeypatch, 200, {}, key=key)

    def fake_get(url, params=None, timeout=None, headers=None):
        calls.append({"url": url, "params": params, "headers": headers or {}})
        return _FakeResponse(*(dates_resp if url.endswith("/dates") else reports_resp))

    monkeypatch.setattr(isc.requests, "get", fake_get)
    return calls


def test_400_bad_date_lists_available_dates(monkeypatch):
    # The reports route answers 400 for a date that is neither YYYY-MM-DD nor a run id;
    # that is the model's mistake, not a missing key, so answer as in-process does.
    calls = _setup_by_path(
        monkeypatch,
        (400, {"detail": "Invalid date"}),
        (200, {"dates": ["2026-12-01", "2026-11-15"]}),
    )
    out = pr._fetch_platform_reports("AAPL", date="last week")
    assert out == (
        "No reports found for AAPL on date 'last week'. "
        "Available dates: 2026-12-01, 2026-11-15."
    )
    assert "couldn't be loaded" not in out
    assert "FLOWDECK_API_KEY" not in out
    assert calls[0]["params"] == {"date": "last week"}


def test_401_on_dated_lookup_still_says_couldnt_be_loaded(monkeypatch):
    _setup_by_path(
        monkeypatch,
        (401, {"detail": "Not authenticated"}),
        (200, {"dates": ["2026-12-01"]}),
        key=None,
    )
    out = pr._fetch_platform_reports("AAPL", date="last week")
    assert "couldn't be loaded" in out
    assert "FLOWDECK_API_KEY" in out
    assert "No reports found" not in out
