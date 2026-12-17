"""email_service was split into email_delivery (sending) and email_brief_format.

Routers and the two mail scripts still import sending and formatting names from
email_service, so it must keep re-exporting the very same objects, and both
scripts must still import.
"""

import importlib.util
import os
from pathlib import Path

import pytest

from services import email_brief_format, email_delivery, email_service

REPO_ROOT = Path(__file__).resolve().parents[2]

DELIVERY_NAMES = [
    "SMTP_TIMEOUT_SECONDS", "SENT", "UNKNOWN", "FAILED",
    "_EMAIL_LOGO_DATA_URI", "_EMAIL_LOGO_PNG_BYTES",
    "_get_api_key", "_get_smtp_password", "_get_agentmail_base", "_get_smtp_host",
    "_get_smtp_port", "_get_smtp_user", "_get_inbox_id",
    "_smtp_send_each", "_api_send_each", "_never_connected", "_deliver", "_delivered_any",
]
BRIEF_NAMES = [
    "BRIEF_SECTION_TOKENS", "_convert_inline_markdown_to_html",
    "_convert_markdown_lists_to_html", "_format_brief_narrative_for_email",
]


@pytest.mark.parametrize("name", DELIVERY_NAMES)
def test_email_service_reexports_delivery_names(name):
    assert getattr(email_service, name) is getattr(email_delivery, name)


@pytest.mark.parametrize("name", BRIEF_NAMES)
def test_email_service_reexports_brief_format_names(name):
    assert getattr(email_service, name) is getattr(email_brief_format, name)


def test_not_configured_check_follows_the_delivery_module(monkeypatch):
    # One patch on email_delivery must cover both the "not configured" check in
    # email_service and the transports, or tests and callers see two answers.
    monkeypatch.setattr(email_delivery, "_get_smtp_password", lambda: None)
    monkeypatch.setattr(email_delivery, "_get_api_key", lambda: None)
    assert email_service.deliver_contact_form_email("Ann", "a@example.invalid", "Hi") == (
        email_service.NOT_CONFIGURED
    )


@pytest.mark.parametrize(
    "script",
    ["backend/scripts/send_email_samples.py", "scripts/send_announcement_email.py"],
)
def test_mail_scripts_still_import(monkeypatch, script):
    # Both scripts chdir at import; monkeypatch restores the working directory.
    monkeypatch.chdir(os.getcwd())
    path = REPO_ROOT / script
    spec = importlib.util.spec_from_file_location(f"_probe_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if script.endswith("send_email_samples.py"):
        assert mod.es is email_service
    else:
        assert mod._deliver is email_delivery._deliver
