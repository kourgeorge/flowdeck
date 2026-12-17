"""Send an already-built email through AgentMail: SMTP first, then the HTTP API.

Split out of email_service.py so fixes to sending (timeouts, retries, the
at-most-once rule) don't mean editing the file that also builds every email.
email_service re-exports these names, so callers and scripts keep importing
them from there.
"""

import os
import base64
import logging
import smtplib
import socket
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from pathlib import Path
from typing import List, Optional

import requests

_EMAIL_LOGO_CID = "flowdeck-logo"

# Same logger name as before the split, so log filters and alerts set up on
# email_service still see the send warnings.
logger = logging.getLogger("services.email_service")

# smtplib waits forever when timeout is None. A mail server that accepts the
# connection but never answers would then block the analysis worker pool, the
# brief scheduler job and sign-up requests, so every send gets a time limit.
SMTP_TIMEOUT_SECONDS = 30


def _get_email_logo_data_uri() -> str:
    """Return the self-contained Flowdeck logo as a data URI for email templates."""
    cached_path = Path(__file__).resolve().parent / "email_logo_data_uri.txt"
    if cached_path.is_file():
        try:
            cached_value = cached_path.read_text().strip()
        except OSError:
            cached_value = ""
        if cached_value.startswith("data:image/"):
            return cached_value

    logo_path = Path(__file__).resolve().parent.parent.parent / "logo.svg"
    if not logo_path.is_file():
        return ""
    try:
        svg_b64 = base64.b64encode(logo_path.read_bytes()).decode("ascii")
    except OSError:
        return ""
    return f"data:image/svg+xml;base64,{svg_b64}"


def _get_email_logo_png_bytes() -> bytes:
    """Extract the embedded PNG bytes from the repo logo.svg for email CID embedding."""
    logo_path = Path(__file__).resolve().parent.parent.parent / "logo.svg"
    if not logo_path.is_file():
        return b""
    try:
        svg_text = logo_path.read_text(encoding="utf-8")
    except OSError:
        return b""

    marker = "data:image/png;base64,"
    start = svg_text.find(marker)
    if start == -1:
        return b""
    start += len(marker)
    end = svg_text.find('"', start)
    if end == -1:
        return b""
    try:
        return base64.b64decode(svg_text[start:end])
    except Exception:
        return b""


_EMAIL_LOGO_DATA_URI = _get_email_logo_data_uri()
_EMAIL_LOGO_PNG_BYTES = _get_email_logo_png_bytes()


def _get_api_key() -> Optional[str]:
    return os.environ.get("AGENTMAIL_API_KEY") or None


def _get_smtp_password() -> Optional[str]:
    """SMTP password: AGENTMAIL_SMTP_PASSWORD when set, else the API key.

    An explicitly set SMTP password is an override (the deploy docs and
    .env.example describe it as "if different from the API key"), so it must
    win even when AGENTMAIL_API_KEY is also present.
    """
    return os.environ.get("AGENTMAIL_SMTP_PASSWORD") or _get_api_key()


def _get_agentmail_base() -> str:
    return os.environ.get("AGENTMAIL_API_BASE_URL", "https://api.agentmail.to/v0")


def _get_smtp_host() -> str:
    return os.environ.get("AGENTMAIL_SMTP_HOST", "smtp.agentmail.to")


def _get_smtp_port() -> int:
    return int(os.environ.get("AGENTMAIL_SMTP_PORT", "465"))


def _get_smtp_user() -> str:
    """SMTP username must be your inbox email (Dashboard → Inboxes). Password = API key."""
    return (
        os.environ.get("AGENTMAIL_SMTP_USER")
        or os.environ.get("AGENTMAIL_INBOX_ID")
        or "flowdeck@agentmail.to"
    )


def _get_inbox_id() -> Optional[str]:
    """Return configured inbox ID or fetch first inbox from API."""
    inbox_id = os.environ.get("AGENTMAIL_INBOX_ID") or None
    if inbox_id:
        return inbox_id
    api_key = _get_api_key()
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{_get_agentmail_base()}/inboxes",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        inboxes = data if isinstance(data, list) else data.get("inboxes", data) or []
        if inboxes:
            first = inboxes[0]
            return first.get("id") or first.get("inbox_id") or str(first)
    except Exception:
        pass
    return None


# Per-recipient SMTP outcomes. "unknown" exists because a timeout (or a dropped
# connection) after the message data went out may still mean the server accepted
# it; re-sending that recipient through the API could deliver the email twice.
SENT = "sent"
UNKNOWN = "unknown"
FAILED = "failed"


def _smtp_send_each(
    to_emails: List[str],
    subject: str,
    text_body: str,
    html_body: str,
    *,
    timeout: Optional[float] = None,
) -> dict:
    """Send via SMTP, one connection per recipient. Returns {email: SENT|UNKNOWN|FAILED}.

    FAILED means we know the message was not delivered (connection refused, login
    rejected, recipient or message rejected by the server), so another transport
    may safely try it. Invalid addresses are skipped and not in the result.
    """
    if timeout is None:
        timeout = SMTP_TIMEOUT_SECONDS
    user = _get_smtp_user()
    password = _get_smtp_password()
    host = _get_smtp_host()
    port = _get_smtp_port()
    outcomes: dict = {}
    for email in to_emails:
        if not email or "@" not in email:
            continue
        if not password:
            outcomes[email] = FAILED
            continue
        sendmail_started = False
        sendmail_returned = False
        try:
            msg = MIMEMultipart("related")
            msg["Subject"] = subject
            msg["From"] = user
            msg["To"] = email
            alt = MIMEMultipart("alternative")
            alt.attach(MIMEText(text_body, "plain"))

            html_part = html_body
            if _EMAIL_LOGO_DATA_URI and _EMAIL_LOGO_PNG_BYTES:
                html_part = html_part.replace(_EMAIL_LOGO_DATA_URI, f"cid:{_EMAIL_LOGO_CID}")
            alt.attach(MIMEText(html_part, "html"))
            msg.attach(alt)

            if _EMAIL_LOGO_PNG_BYTES and f"cid:{_EMAIL_LOGO_CID}" in html_part:
                logo_part = MIMEImage(_EMAIL_LOGO_PNG_BYTES, _subtype="png")
                logo_part.add_header("Content-ID", f"<{_EMAIL_LOGO_CID}>")
                logo_part.add_header("Content-Disposition", "inline", filename="flowdeck-logo.png")
                msg.attach(logo_part)

            with smtplib.SMTP_SSL(host, port, timeout=timeout) as server:
                server.login(user, password)
                sendmail_started = True
                server.sendmail(user, [email], msg.as_string())
                sendmail_returned = True
            outcomes[email] = SENT
        except (socket.timeout, TimeoutError):
            if sendmail_returned:
                # The server accepted the message; only the closing QUIT hung.
                outcomes[email] = SENT
            elif not sendmail_started:
                # Timed out while connecting or logging in (T-248's hung server that
                # accepts the socket but never answers): no message data was sent,
                # so the API can safely try this recipient.
                logger.warning("SMTP connect/login to %s timed out after %ss; not delivered", host, timeout)
                outcomes[email] = FAILED
            else:
                logger.warning("SMTP send to %s timed out after %ss; delivery unknown", host, timeout)
                outcomes[email] = UNKNOWN
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            # The server answered with a rejection, so nothing was delivered.
            outcomes[email] = FAILED
        except Exception:
            if sendmail_returned:
                outcomes[email] = SENT
            elif sendmail_started:
                # Connection dropped while the message was in flight.
                outcomes[email] = UNKNOWN
            else:
                outcomes[email] = FAILED
    return outcomes


def _api_send_each(
    to_emails: List[str],
    subject: str,
    text_body: str,
    html_body: str,
) -> dict:
    """Send via the AgentMail HTTP API. Returns {email: SENT|UNKNOWN|FAILED}."""
    api_key = _get_api_key()
    inbox_id = _get_inbox_id() if api_key else None
    valid = [e for e in to_emails if e and "@" in e]
    if not api_key or not inbox_id:
        return {e: FAILED for e in valid}
    url = f"{_get_agentmail_base()}/inboxes/{inbox_id}/messages/send"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    outcomes: dict = {}
    for email in valid:
        payload = {"to": [email], "subject": subject, "text": text_body, "html": html_body}
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=15)
            # A non-2xx answer means AgentMail read the request and refused it, so
            # nothing went out and a retry is safe.
            outcomes[email] = SENT if r.status_code in (200, 201) else FAILED
        except requests.ConnectTimeout:
            # Must come before Timeout (it is a subclass): we never connected.
            outcomes[email] = FAILED
        except requests.Timeout:
            outcomes[email] = UNKNOWN
        except requests.ConnectionError as exc:
            # AgentMail can read the whole body and then hang up, which requests
            # also reports as ConnectionError. Since T-349 FAILED watchlist rows are
            # retried, so only a connection that never opened counts as failed;
            # otherwise users got the same morning email 2-3 times.
            outcomes[email] = FAILED if _never_connected(exc) else UNKNOWN
        except Exception:
            outcomes[email] = FAILED
    return outcomes


def _never_connected(exc: BaseException) -> bool:
    """True if a requests ConnectionError came from failing to open the socket.

    urllib3 reports refused connections and DNS failures as NewConnectionError
    (NameResolutionError is a subclass), wrapped in MaxRetryError.reason inside
    the requests exception's args. A drop after connecting is a ProtocolError
    instead (e.g. "Connection aborted", RemoteDisconnected).
    """
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    seen = set()
    stack = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, NewConnectionError):
            return True
        if isinstance(e, MaxRetryError):
            stack.append(e.reason)
        stack.extend(a for a in getattr(e, "args", ()) if isinstance(a, BaseException))
        stack.append(e.__cause__)
        stack.append(e.__context__)
    return False


def _deliver(
    to_emails: List[str],
    subject: str,
    text_body: str,
    html_body: str,
) -> dict:
    """Send each recipient the email at most once across SMTP and the HTTP API.

    SMTP goes first when configured. Only recipients whose SMTP attempt surely
    failed before delivery (including a timeout while connecting or logging in)
    are retried through the API; a recipient whose SMTP send timed out after the
    message went out may already have the email, so they are not retried (a
    timeout used to send the whole subscriber list a second copy). Without SMTP
    the API is used for everyone.

    Returns {"sent": [...], "unknown": [...], "failed": [...]}.
    """
    outcomes: dict = {}
    if _get_smtp_password():
        outcomes = _smtp_send_each(to_emails, subject, text_body, html_body)
        retry = [e for e, o in outcomes.items() if o == FAILED]
    else:
        retry = [e for e in to_emails if e and "@" in e]
    if retry and _get_api_key():
        outcomes.update(_api_send_each(retry, subject, text_body, html_body))
    else:
        for e in retry:
            outcomes.setdefault(e, FAILED)
    summary = {
        status: [e for e, o in outcomes.items() if o == status]
        for status in (SENT, UNKNOWN, FAILED)
    }
    if summary[UNKNOWN] or summary[FAILED]:
        logger.warning(
            "Email %r: sent=%d unknown=%d failed=%d (unknown: %s; failed: %s)",
            subject, len(summary[SENT]), len(summary[UNKNOWN]), len(summary[FAILED]),
            ", ".join(summary[UNKNOWN]), ", ".join(summary[FAILED]),
        )
    else:
        logger.info("Email %r: sent=%d", subject, len(summary[SENT]))
    return summary


def _delivered_any(to_emails: List[str], subject: str, text_body: str, html_body: str) -> bool:
    """True when at least one recipient is confirmed delivered."""
    return bool(_deliver(to_emails, subject, text_body, html_body)[SENT])
