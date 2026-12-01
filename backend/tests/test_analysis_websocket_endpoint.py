"""/ws/analyses/{id} endpoint: auth gate, ping, bad run id, status errors and connection cleanup."""
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from routers import analyses


class FakeQuery:
    def __init__(self, user):
        self.user = user

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self.user


class FakeDb:
    def __init__(self, user):
        self.user = user
        self.closed = False

    def query(self, *_args, **_kwargs):
        return FakeQuery(self.user)

    def close(self):
        self.closed = True


class FakeService:
    def __init__(self, status=None):
        self.status = status

    def get_analysis_status(self, run_id):
        return self.status


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(analyses, "active_connections", {})
    monkeypatch.setattr(analyses, "_send_locks", {})
    monkeypatch.setattr(analyses, "_main_loop", None)
    monkeypatch.setattr(analyses, "decode_token", lambda t: "sub-1" if t == "good" else None)
    monkeypatch.setattr(analyses, "SessionLocal", lambda: FakeDb(object()))
    monkeypatch.setattr(analyses.app_services, "get_analysis_service", lambda: FakeService(None))
    app = FastAPI()
    app.include_router(analyses.ws_router)
    return TestClient(app)


def _close_code(client, url):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(url) as ws:
            ws.receive_text()
    return exc.value.code, exc.value.reason


def test_missing_token_closes_with_4001(client):
    code, reason = _close_code(client, "/ws/analyses/7")
    assert code == 4001
    assert reason == "Missing authentication token"


def test_garbage_token_closes_with_4001(client):
    code, reason = _close_code(client, "/ws/analyses/7?token=garbage")
    assert code == 4001
    assert reason == "Invalid or expired token"


def test_valid_token_but_user_gone_closes_with_user_not_found(client, monkeypatch):
    monkeypatch.setattr(analyses, "SessionLocal", lambda: FakeDb(None))
    code, reason = _close_code(client, "/ws/analyses/7?token=good")
    assert code == 4001
    assert reason == "User not found"


def test_rejected_socket_is_never_registered(client):
    _close_code(client, "/ws/analyses/7?token=garbage")
    assert analyses.active_connections == {}


def test_ping_gets_pong(client):
    with client.websocket_connect("/ws/analyses/7?token=good") as ws:
        ws.send_text("ping")
        assert ws.receive_json() == {"type": "pong"}


def test_get_status_on_unknown_run_returns_error_frame(client):
    with client.websocket_connect("/ws/analyses/7?token=good") as ws:
        ws.send_text("get_status")
        assert ws.receive_json() == {"type": "error", "message": "Analysis not found or completed"}


def test_get_status_on_known_run_returns_status_frame(client, monkeypatch):
    status = {"status": "running", "ticker": "AAPL", "date": "2026-11-16"}
    monkeypatch.setattr(analyses.app_services, "get_analysis_service", lambda: FakeService(status))
    with client.websocket_connect("/ws/analyses/7?token=good") as ws:
        first = ws.receive_json()
        assert first["type"] == "status"
        ws.send_text("get_status")
        frame = ws.receive_json()
    assert frame["type"] == "status"
    assert frame["data"]["ticker"] == "AAPL"
    assert frame["data"]["live_trace"] == []


def test_non_numeric_run_id_ends_socket_and_leaves_no_entry(client):
    # int("abc") raises inside the handler; the blanket except swallows it, so the
    # client just sees the socket close with no frame and no error message.
    with client.websocket_connect("/ws/analyses/abc?token=good") as ws:
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    assert analyses.active_connections == {}


def test_connection_is_registered_while_open_and_removed_after_disconnect(client):
    with client.websocket_connect("/ws/analyses/7?token=good") as ws:
        ws.send_text("ping")
        ws.receive_json()
        assert len(analyses.active_connections.get("7", ())) == 1
    assert "7" not in analyses.active_connections
