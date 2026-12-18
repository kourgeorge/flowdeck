"""Each recipient gets an email at most once across SMTP and the HTTP API.

An SMTP timeout may come after the server accepted the message, so falling back
to the API for the whole list used to send every subscriber a second copy; and
a partial SMTP failure used to count as success, silently dropping the rest.
"""

import smtplib
import socket
from types import SimpleNamespace

from services import email_delivery, email_service


def _fake_smtp(behaviour):
    """behaviour: email -> "ok" | "timeout" | "refused" | "login"."""
    sent_smtp = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def login(self, user, password):
            pass

        def sendmail(self, from_addr, to_addrs, msg):
            (email,) = to_addrs
            mode = behaviour[email]
            if mode == "timeout":
                raise socket.timeout("timed out")
            if mode == "refused":
                raise smtplib.SMTPRecipientsRefused({email: (550, b"no such user")})
            if mode == "login":
                raise AssertionError("sendmail reached after failed login")
            sent_smtp.append(email)

    def factory(host, port, timeout=None, **kwargs):
        smtp = FakeSMTP(host, port, timeout=timeout)
        if any(m == "login" for m in behaviour.values()):
            def bad_login(user, password):
                raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
            smtp.login = bad_login
        return smtp

    return factory, sent_smtp


def _setup(monkeypatch, behaviour=None, smtp_configured=True):
    monkeypatch.setattr(email_delivery, "_get_api_key", lambda: "key")
    monkeypatch.setattr(email_delivery, "_get_inbox_id", lambda: "inbox")
    monkeypatch.setattr(email_delivery, "_get_smtp_password", lambda: "pw" if smtp_configured else None)
    factory, sent_smtp = _fake_smtp(behaviour or {})
    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", factory)

    api_calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        api_calls.append(list(json["to"]))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(email_delivery.requests, "post", fake_post)
    return sent_smtp, api_calls


EMAILS = ["a@example.invalid", "b@example.invalid", "c@example.invalid"]


def test_smtp_timeouts_are_never_resent_via_api(monkeypatch):
    sent_smtp, api_calls = _setup(monkeypatch, {e: "timeout" for e in EMAILS})
    result = email_service.send_report_notification(EMAILS, "AAPL", "BUY", 0.7)
    assert api_calls == []
    assert sent_smtp == []
    # Nothing is confirmed delivered, so the caller is told so.
    assert result is False
    summary = email_delivery._deliver(EMAILS, "s", "t", "<p>h</p>")
    assert summary == {"sent": [], "unknown": EMAILS, "failed": []}


def test_only_recipients_refused_before_delivery_go_to_api(monkeypatch):
    behaviour = {EMAILS[0]: "ok", EMAILS[1]: "refused", EMAILS[2]: "refused"}
    sent_smtp, api_calls = _setup(monkeypatch, behaviour)
    result = email_service.send_report_notification(EMAILS, "AAPL", "BUY", 0.7)
    assert result is True
    assert sent_smtp == [EMAILS[0]]
    assert sorted(api_calls) == [[EMAILS[1]], [EMAILS[2]]]


def test_smtp_login_failure_sends_everyone_via_api_once(monkeypatch):
    sent_smtp, api_calls = _setup(monkeypatch, {e: "login" for e in EMAILS})
    result = email_service.send_report_notification(EMAILS, "AAPL", "BUY", 0.7)
    assert result is True
    assert sent_smtp == []
    assert sorted(api_calls) == [[e] for e in EMAILS]


def test_smtp_connect_timeout_sends_everyone_via_api_once(monkeypatch):
    # A hung server that never answers the connection: nothing was delivered.
    sent_smtp, api_calls = _setup(monkeypatch)

    def hung(*args, **kwargs):
        raise socket.timeout("timed out")

    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", hung)
    assert email_service.send_report_notification(EMAILS, "AAPL", "BUY", 0.7) is True
    assert sorted(api_calls) == [[e] for e in EMAILS]


def test_smtp_login_timeout_sends_everyone_via_api_once(monkeypatch):
    sent_smtp, api_calls = _setup(monkeypatch, {e: "ok" for e in EMAILS})
    factory = email_delivery.smtplib.SMTP_SSL

    def hung_login(*args, **kwargs):
        smtp = factory(*args, **kwargs)

        def login(user, password):
            raise socket.timeout("timed out")

        smtp.login = login
        return smtp

    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", hung_login)
    assert email_service.send_report_notification(EMAILS, "AAPL", "BUY", 0.7) is True
    assert sent_smtp == []
    assert sorted(api_calls) == [[e] for e in EMAILS]


def test_smtp_not_configured_uses_api_only(monkeypatch):
    def no_smtp(*args, **kwargs):
        raise AssertionError("SMTP must not be used when it is not configured")

    sent_smtp, api_calls = _setup(monkeypatch, smtp_configured=False)
    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", no_smtp)
    assert email_service.send_report_notification(EMAILS, "AAPL", "BUY", 0.7) is True
    assert sorted(api_calls) == [[e] for e in EMAILS]


def test_single_recipient_senders_do_not_double_send_on_timeout(monkeypatch):
    one = "a@example.invalid"
    _, api_calls = _setup(monkeypatch, {one: "timeout", email_service.CONTACT_FORM_RECIPIENT: "timeout",
                                        email_service.ADMIN_SUBSCRIBE_NOTIFY_EMAIL: "timeout"})
    assert email_service.send_welcome_email(one) is False
    assert email_service.send_subscription_confirmation(one, "AAPL") is False
    assert email_service.send_contact_form_email("Ann", one, "Hi") is False
    email_service.notify_admin_new_subscription(one, "AAPL")
    assert api_calls == []


WATCHLIST_ARTICLE = {
    "headline": "Test moves",
    "introduction": "Intro.",
    "sections": [{"heading": "Why", "body": "Because."}],
    "watch_next": "Next week.",
    "sources": [{"title": "Filing", "url": "https://example.com/filing"}],
}
WATCHLIST_MOVES = [{"ticker": "TEST", "change_percent": -7, "session_date": "2026-10-05", "price_basis": "close"}]


def _send_watchlist(email):
    return email_service.deliver_watchlist_update_email(email,WATCHLIST_ARTICLE, WATCHLIST_MOVES, "2026-10-06")


def test_watchlist_email_falls_back_to_api_when_smtp_login_refused(monkeypatch):
    # Before T-341 the watchlist email picked SMTP by hand, so a refused
    # login meant the user got no morning email at all.
    email = "w@example.invalid"
    sent_smtp, api_calls = _setup(monkeypatch, {email: "login"})
    assert _send_watchlist(email) == email_service.SENT
    assert sent_smtp == []
    assert api_calls == [[email]]


def test_watchlist_email_is_not_resent_after_smtp_timeout(monkeypatch):
    email = "w@example.invalid"
    sent_smtp, api_calls = _setup(monkeypatch, {email: "timeout"})
    # UNKNOWN, not FAILED: a FAILED row is retried, which would send a second copy.
    assert _send_watchlist(email) == email_service.UNKNOWN
    assert api_calls == []


# --- HTTP API outcomes -------------------------------------------------------
# Since T-349 FAILED watchlist rows are retried, so the API path must only say
# FAILED when the request surely never reached AgentMail.

import http.client

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError


def _dropped_after_send():
    # What requests raises when the server reads the body and then hangs up.
    return requests.ConnectionError(
        ProtocolError("Connection aborted.", http.client.RemoteDisconnected(
            "Remote end closed connection without response"))
    )


def _connection_refused():
    reason = NewConnectionError(None, "Failed to establish a new connection: [Errno 61] Connection refused")
    return requests.ConnectionError(MaxRetryError(None, "/inboxes/inbox/messages/send", reason))


@pytest.mark.parametrize(
    "result, expected",
    [
        (_dropped_after_send(), email_service.UNKNOWN),
        (requests.ConnectTimeout("connect timed out"), email_service.FAILED),
        (_connection_refused(), email_service.FAILED),
        (requests.ReadTimeout("read timed out"), email_service.UNKNOWN),
        (SimpleNamespace(status_code=500), email_service.FAILED),
        (SimpleNamespace(status_code=200), email_service.SENT),
    ],
    ids=["dropped", "connect-timeout", "refused", "read-timeout", "http-500", "http-200"],
)
def test_api_send_outcomes(monkeypatch, result, expected):
    _setup(monkeypatch, smtp_configured=False)

    def fake_post(url, headers=None, json=None, timeout=None):
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(email_delivery.requests, "post", fake_post)
    assert email_delivery._api_send_each(["a@example.invalid"], "s", "t", "<p>h</p>") == {
        "a@example.invalid": expected
    }


@pytest.mark.parametrize(
    "api_key, smtp_password, expected",
    [
        ("api-key", "smtp-pw", "smtp-pw"),
        ("api-key", None, "api-key"),
        (None, "smtp-pw", "smtp-pw"),
        (None, None, None),
    ],
)
def test_smtp_password_prefers_explicit_override(monkeypatch, api_key, smtp_password, expected):
    # The docs call AGENTMAIL_SMTP_PASSWORD an override "if different from the
    # API key", so a deliberately set password must not be shadowed by the key.
    for name, value in (("AGENTMAIL_API_KEY", api_key), ("AGENTMAIL_SMTP_PASSWORD", smtp_password)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert email_delivery._get_smtp_password() == expected
