"""Every SMTP send must have a time limit.

smtplib waits forever with timeout=None, so a mail server that accepts the
connection but never answers used to block analysis workers, the brief
scheduler and sign-up requests.
"""

import math
import socket
import time
from types import SimpleNamespace

from services import email_delivery, email_service


class _RecordingSMTP:
    timeouts: list = []

    def __init__(self, host, port, timeout=None, **kwargs):
        _RecordingSMTP.timeouts.append(timeout)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        pass

    def sendmail(self, from_addr, to_addrs, msg):
        pass


class _FakeQuery:
    def __init__(self, result):
        self._result = result

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._result


class _FakeSession:
    """Returns the execution first, then the report, as send_daily_digest_email_to_user queries them."""

    def __init__(self, results):
        self._results = list(results)

    def query(self, *args, **kwargs):
        return _FakeQuery(self._results.pop(0))

    def close(self):
        pass


def _use_smtp_only(monkeypatch):
    monkeypatch.setattr(email_delivery, "_get_smtp_password", lambda: "pw")
    monkeypatch.setattr(email_delivery, "_get_api_key", lambda: None)


def _brief_session(span_label):
    ex = SimpleNamespace(id=7)
    report = SimpleNamespace(
        metadata_json=f'{{"digest_date": "2026-12-10", "span_label": "{span_label}"}}',
        content="Markets were calm.",
    )
    return lambda: _FakeSession([ex, report])


def test_every_public_sender_passes_a_finite_smtp_timeout(monkeypatch):
    _use_smtp_only(monkeypatch)
    _RecordingSMTP.timeouts = []
    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", _RecordingSMTP)
    monkeypatch.setattr(email_delivery.smtplib, "SMTP", _RecordingSMTP)
    from services import share_service
    monkeypatch.setattr(share_service, "get_share_url", lambda execution_id: None)

    senders = [
        lambda: email_service.send_report_notification(["a@example.invalid"], "AAPL", "BUY", 0.7),
        lambda: email_service.notify_admin_new_subscription("a@example.invalid", "AAPL"),
        lambda: email_service.send_contact_form_email("Ann", "a@example.invalid", "Hello"),
        lambda: email_service.send_welcome_email("a@example.invalid"),
        lambda: email_service.send_subscription_confirmation("a@example.invalid", "AAPL"),
    ]
    for span_label in ("Daily", "Weekly"):
        def brief(span_label=span_label):
            monkeypatch.setattr(email_service, "SessionLocal", _brief_session(span_label))
            return email_service.send_daily_digest_email_to_user(7, "a@example.invalid")
        senders.append(brief)

    for send in senders:
        before = len(_RecordingSMTP.timeouts)
        send()
        new = _RecordingSMTP.timeouts[before:]
        assert new, f"sender {send} did not reach SMTP"
        for timeout in new:
            assert timeout is not None and math.isfinite(timeout) and timeout > 0


def test_silent_smtp_server_makes_send_return_false_quickly(monkeypatch):
    _use_smtp_only(monkeypatch)
    monkeypatch.setattr(email_delivery, "SMTP_TIMEOUT_SECONDS", 1)

    # Listening socket that the kernel accepts connections on but which never
    # sends a byte, like a mail server that hangs after the TCP handshake.
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    try:
        port = server.getsockname()[1]
        monkeypatch.setattr(email_delivery, "_get_smtp_host", lambda: "127.0.0.1")
        monkeypatch.setattr(email_delivery, "_get_smtp_port", lambda: port)

        start = time.monotonic()
        result = email_service.send_welcome_email("a@example.invalid")
        elapsed = time.monotonic() - start
    finally:
        server.close()

    assert result is False
    assert elapsed < 3
