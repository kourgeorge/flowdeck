"""fetch_article_text must bound both total time and body size.

httpx's ``timeout`` is per read, so a publisher trickling one byte at a time
never trips it, and ``resp.text`` loads the whole body whatever its size. One
such page used to stall the whole news enrichment step (it waits for every
fetch). These tests run a real local HTTP server to prove the limits hold.
"""

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ai_engine.tradingagents.agents.utils import article_fetcher
from ai_engine.tradingagents.agents.utils.article_fetcher import fetch_article_text

_PARAGRAPH = (
    "<p>The company reported quarterly revenue well above analyst expectations "
    "and raised its full-year guidance.</p>"
)
_SMALL_PAGE = f"<html><body><article>{_PARAGRAPH * 5}</article></body></html>".encode()

# How much of the "huge" bodies the handler managed to write before the
# client hung up; lets the tests prove the client stopped early.
_sent = {}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep pytest output quiet
        pass

    def do_GET(self):
        try:
            if self.path == "/small":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(_SMALL_PAGE)))
                self.end_headers()
                self.wfile.write(_SMALL_PAGE)
            elif self.path == "/trickle":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                for _ in range(30):
                    self.wfile.write(b"a")
                    self.wfile.flush()
                    time.sleep(1)
            elif self.path == "/huge-chunked":
                # No Content-Length: the cap must be enforced while reading.
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                chunk = b"<p>" + b"x" * 8192 + b"</p>"
                total = 0
                for _ in range(2000):  # ~16 MB if nobody stops us
                    self.wfile.write(chunk)
                    total += len(chunk)
                    _sent["huge-chunked"] = total
            elif self.path == "/big-length":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(50 * 1024 * 1024))
                self.end_headers()
                self.wfile.write(b"<p>" + b"x" * 1024)
                self.wfile.flush()
                time.sleep(5)
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.fixture(scope="module")
def server_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_small_page_still_returns_text(server_url):
    text = fetch_article_text(f"{server_url}/small", timeout=5)
    assert text
    assert "quarterly revenue" in text


def test_trickling_server_is_cut_off_by_total_time_limit(server_url):
    start = time.monotonic()
    assert fetch_article_text(f"{server_url}/trickle", timeout=2) is None
    assert time.monotonic() - start < 3.0


def test_body_over_cap_returns_none_without_reading_it_all(server_url):
    cap = 64 * 1024
    assert fetch_article_text(f"{server_url}/huge-chunked", timeout=10, max_bytes=cap) is None
    # Give the handler a moment to notice the closed socket.
    time.sleep(0.5)
    assert _sent.get("huge-chunked", 0) < 8 * 1024 * 1024


def test_big_content_length_refused_before_reading(server_url):
    start = time.monotonic()
    assert fetch_article_text(f"{server_url}/big-length", timeout=4) is None
    # The handler sleeps 5 s after the first KB; refusing on the header alone
    # returns well before either that or the timeout.
    assert time.monotonic() - start < 1.5


def test_default_cap_is_two_megabytes():
    assert article_fetcher._MAX_BYTES == 2 * 1024 * 1024
