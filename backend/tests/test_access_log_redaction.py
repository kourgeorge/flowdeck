"""Login tokens in /ws/analyses/{id}?token=<JWT> must never reach access logs."""

import io
import json
import logging
import logging.config
import re
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
FAKE_TOKEN = "eyJabc.def.ghi"


@pytest.fixture
def configured_logging(monkeypatch):
    """Apply uvicorn_logging.json, but write both handlers into a buffer."""
    config = json.loads((BACKEND / "uvicorn_logging.json").read_text())
    config["handlers"]["access"]["stream"] = "ext://sys.stdout"
    config["handlers"]["default"]["stream"] = "ext://sys.stdout"
    buf = io.StringIO()
    monkeypatch.setattr("sys.stdout", buf)
    loggers = ["uvicorn", "uvicorn.error", "uvicorn.access"]
    saved = {n: (logging.getLogger(n).handlers[:], logging.getLogger(n).propagate,
                 logging.getLogger(n).level) for n in loggers}
    root = logging.getLogger()
    saved_root = (root.handlers[:], root.level)
    logging.config.dictConfig(config)
    yield buf
    for n, (handlers, propagate, level) in saved.items():
        lg = logging.getLogger(n)
        lg.handlers, lg.propagate, lg.level = handlers, propagate, level
    root.handlers, root.level = saved_root


def _emit_access(path):
    # Same message/args shape uvicorn's h11/httptools protocols use.
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", path, "1.1", 101
    )


def test_access_record_token_is_redacted(configured_logging):
    _emit_access(f"/ws/analyses/1?token={FAKE_TOKEN}")
    out = configured_logging.getvalue()
    assert "GET /ws/analyses/1?token=[redacted] HTTP/1.1" in out
    assert FAKE_TOKEN not in out


def test_access_token_and_other_params(configured_logging):
    _emit_access(f"/ws/x?a=1&access_token={FAKE_TOKEN}&b=2&refresh_token=zzz")
    out = configured_logging.getvalue()
    assert "?a=1&access_token=[redacted]&b=2&refresh_token=[redacted]" in out
    assert FAKE_TOKEN not in out and "zzz" not in out


def test_record_without_token_is_unchanged(configured_logging):
    _emit_access("/api/analyses?limit=5&page=2")
    out = configured_logging.getvalue()
    assert "GET /api/analyses?limit=5&page=2 HTTP/1.1" in out
    assert "[redacted]" not in out


def test_websocket_handshake_line_on_error_logger_is_redacted(configured_logging):
    # uvicorn logs WebSocket handshakes via uvicorn.error, not uvicorn.access.
    logging.getLogger("uvicorn.error").info(
        '%s - "WebSocket %s" [accepted]', "127.0.0.1:5000",
        f"/ws/analyses/1?token={FAKE_TOKEN}",
    )
    out = configured_logging.getvalue()
    assert '"WebSocket /ws/analyses/1?token=[redacted]" [accepted]' in out
    assert FAKE_TOKEN not in out


def test_preformatted_message_is_redacted(configured_logging):
    logging.getLogger("uvicorn.error").info(f"opening /ws/analyses/1?token={FAKE_TOKEN}")
    out = configured_logging.getvalue()
    assert "token=[redacted]" in out
    assert FAKE_TOKEN not in out


def test_dockerfile_cmd_uses_log_config():
    text = (ROOT / "docker" / "backend.Dockerfile").read_text()
    cmd_lines = [l for l in text.splitlines() if l.startswith("CMD ")]
    assert len(cmd_lines) == 1
    cmd = json.loads(cmd_lines[0][len("CMD "):])
    i = cmd.index("--log-config")
    assert cmd[i + 1] == "uvicorn_logging.json"


def _location_block(conf, name):
    m = re.search(r"location\s+" + re.escape(name) + r"\s*\{", conf)
    assert m, f"no location {name}"
    depth, i = 1, m.end()
    while depth:
        depth += {"{": 1, "}": -1}.get(conf[i], 0)
        i += 1
    return conf[m.end():i - 1]


def test_nginx_ws_location_does_not_log_query():
    conf = (ROOT / "docker" / "nginx.conf").read_text()
    block = _location_block(conf, "/ws")
    directives = re.findall(r"^\s*access_log\s+([^;]+);", block, re.M)
    assert directives, "/ws must set its own access_log (the default logs $request)"
    for d in directives:
        parts = d.split()
        if parts == ["off"]:
            continue
        assert len(parts) >= 2, "access_log without a format uses 'combined' ($request)"
        fmt = re.search(r"log_format\s+" + re.escape(parts[1]) + r"\s+(.*?);", conf, re.S)
        assert fmt, f"log_format {parts[1]} not defined"
        # $request is the full request line, query included; $request_method is fine.
        leaky = re.findall(r"\$(args|request_uri|query_string|request|arg_\w+)\b", fmt.group(1))
        assert not leaky, f"{leaky} would log the token"
