"""The announcement script must send each user at most once and report who failed.

It mails every user, so the old "SMTP sent anyone -> done, else API for all"
fallback either skipped the refused people or double-sent the whole list.
"""

import importlib.util
import os
from pathlib import Path

import services.email_delivery as email_delivery
import services.email_service as es

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "send_announcement_email.py"


def _load_script(monkeypatch):
    # The script chdirs to the repo root at import; monkeypatch restores cwd afterwards.
    monkeypatch.chdir(os.getcwd())
    spec = importlib.util.spec_from_file_location("send_announcement_email", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_partial_smtp_failure_retries_only_failed_and_reports(monkeypatch, capsys):
    mod = _load_script(monkeypatch)
    smtp_calls, api_calls = [], []

    def fake_smtp(to_emails, *a, **k):
        smtp_calls.extend(to_emails)
        return {"a@x.com": es.SENT, "b@x.com": es.FAILED, "c@x.com": es.UNKNOWN}

    def fake_api(to_emails, *a, **k):
        api_calls.extend(to_emails)
        return {e: es.FAILED for e in to_emails}

    monkeypatch.setattr(email_delivery, "_get_smtp_password", lambda: "pw")
    monkeypatch.setattr(email_delivery, "_get_api_key", lambda: "key")
    monkeypatch.setattr(mod, "_get_smtp_password", lambda: "pw")
    monkeypatch.setattr(mod, "_get_api_key", lambda: "key")
    monkeypatch.setattr(email_delivery, "_smtp_send_each", fake_smtp)
    monkeypatch.setattr(email_delivery, "_api_send_each", fake_api)

    recipients = ["a@x.com", "b@x.com", "c@x.com"]
    summary = mod.deliver_announcement(recipients, "s", "t", "<p>h</p>")

    assert api_calls == ["b@x.com"]
    all_attempts = smtp_calls + api_calls
    assert all_attempts.count("a@x.com") == 1
    assert all_attempts.count("c@x.com") == 1
    assert summary["sent"] == ["a@x.com"]
    assert summary["failed"] == ["b@x.com"]
    assert summary["unknown"] == ["c@x.com"]
    out = capsys.readouterr().out
    assert "b@x.com" in out and "c@x.com" in out

    monkeypatch.setattr(mod, "build_announcement_email", lambda: ("s", "t", "<p>h</p>"))
    assert mod.send_announcement_email(recipients) is False


def test_api_retry_success_counts_as_ok(monkeypatch):
    mod = _load_script(monkeypatch)
    monkeypatch.setattr(email_delivery, "_get_smtp_password", lambda: "pw")
    monkeypatch.setattr(email_delivery, "_get_api_key", lambda: "key")
    monkeypatch.setattr(mod, "_get_smtp_password", lambda: "pw")
    monkeypatch.setattr(mod, "_get_api_key", lambda: "key")
    monkeypatch.setattr(
        email_delivery, "_smtp_send_each", lambda to, *a, **k: {"a@x.com": es.SENT, "b@x.com": es.FAILED}
    )
    monkeypatch.setattr(email_delivery, "_api_send_each", lambda to, *a, **k: {e: es.SENT for e in to})
    monkeypatch.setattr(mod, "build_announcement_email", lambda: ("s", "t", "<p>h</p>"))
    assert mod.send_announcement_email(["a@x.com", "b@x.com"]) is True


def test_no_transport_configured(monkeypatch, capsys):
    mod = _load_script(monkeypatch)
    monkeypatch.setattr(mod, "_get_smtp_password", lambda: None)
    monkeypatch.setattr(mod, "_get_api_key", lambda: None)

    def boom(*a, **k):
        raise AssertionError("must not try to send")

    monkeypatch.setattr(mod, "_deliver", boom)
    assert mod.deliver_announcement(["a@x.com"], "s", "t", "h") is None
    assert "No email transport configured" in capsys.readouterr().out
