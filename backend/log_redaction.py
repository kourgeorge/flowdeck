"""Logging filter that blanks login tokens in URLs before they reach a log.

The analysis WebSocket takes its JWT as ``/ws/analyses/{id}?token=<JWT>``
(browsers cannot set headers on a WebSocket), and those tokens stay valid for
7 days. uvicorn writes the full path with query both in ``uvicorn.access``
(HTTP request line) and in ``uvicorn.error`` (the ``"WebSocket <path>"
[accepted]`` handshake line), so anyone who could read the logs could act as
the user. The filter is attached to the handlers in ``uvicorn_logging.json``.
"""

from __future__ import annotations

import logging
import re

# Any query parameter whose name ends in "token" (token, access_token,
# refresh_token, id_token, ...). The value runs until the next "&", "#",
# whitespace or quote, which is where a request line or quoted path ends.
_TOKEN_PARAM = re.compile(r"(?i)([?&;][\w.\-]*token=)[^&#\s\"']*")
REDACTED = "[redacted]"


def redact_tokens(text: str) -> str:
    """Return ``text`` with every ``...token=<value>`` query value replaced."""
    if "token=" not in text.lower():
        return text
    return _TOKEN_PARAM.sub(lambda m: m.group(1) + REDACTED, text)


def _redact_value(value):
    return redact_tokens(value) if isinstance(value, str) else value


class TokenRedactionFilter(logging.Filter):
    """Rewrites token query values in a record's message and args in place.

    The args tuple keeps its length and order: uvicorn's AccessFormatter
    unpacks it positionally (client_addr, method, full_path, ...).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_tokens(record.msg)
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(_redact_value(a) for a in args)
        elif isinstance(args, dict):
            record.args = {k: _redact_value(v) for k, v in args.items()}
        return True
