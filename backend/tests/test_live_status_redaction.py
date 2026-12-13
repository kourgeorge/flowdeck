"""Live analysis status and WebSocket frames: non-admins get no raw tool output,
prompts, tool inputs, provider errors, cost or raw graph chunk; admins get it all."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from auth import get_current_user
from routers import analyses

INTERNAL_ERROR = "500 Server Error for url: http://info-service.internal:8000/quote"
PROMPT = "You are the analyst. User context: owner@example.com, born 1980-01-01"
PRIVATE_KEYS = ("message_preview", "observation_preview", "tool_args", "tool_calls", "extra", "usage", "cost_usd", "chunk")
PRIVATE_TEXT = (INTERNAL_ERROR, "info-service.internal", PROMPT, "owner@example.com", "sk-fake-key-123", "RAW-GRAPH-STATE")


def _status():
    return {
        "analysis_run_id": 7, "ticker": "AAPL", "date": "2026-12-13", "status": "running",
        "agent_statuses": {"Market Analyst": "in_progress", "News Analyst": "completed"},
        "current_agent": "Market Analyst", "current_agents": ["Market Analyst"],
        "reports": {"news_report": "News is fine."},
        "live_activities": [
            {"id": "7-1", "kind": "tool_call", "agent": "Market Analyst", "tool_name": "get_quote",
             "status": "started", "summary": "Market Analyst calling get_quote",
             "detail": '{"ticker": "AAPL", "api_key": "sk-fake-key-123"}', "captured_at": "t1"},
            {"id": "7-2", "kind": "tool_result", "agent": "Market Analyst", "tool_name": "get_quote",
             "status": "completed", "summary": "get_quote returned data", "detail": INTERNAL_ERROR,
             "captured_at": "t2"},
            {"id": "7-3", "kind": "reasoning", "agent": "Market Analyst", "status": "running",
             "summary": f"The tool said {INTERNAL_ERROR}", "captured_at": "t3"},
        ],
        "live_trace": [
            {"agent": "Market Analyst", "phase": "analysis", "kind": "llm_decision",
             "status": "tool_calls_requested", "summary": "Market Analyst requested 1 tool call(s)",
             "message_preview": PROMPT, "tool_calls": [{"name": "get_quote", "args": {"api_key": "sk-fake-key-123"}}],
             "usage": {"input_tokens": 10, "cost_usd": 0.5}, "captured_at": "t1"},
            {"agent": "Market Analyst", "phase": "analysis", "kind": "tool_call", "status": "started",
             "summary": "Market Analyst calling get_quote", "tool_name": "get_quote",
             "tool_args": {"api_key": "sk-fake-key-123"}, "captured_at": "t2"},
            {"agent": "Market Analyst", "phase": "analysis", "kind": "tool_result", "status": "failed",
             "summary": "get_quote returned data", "tool_name": "get_quote",
             "observation_preview": INTERNAL_ERROR, "output_preview": INTERNAL_ERROR,
             "extra": {"error": INTERNAL_ERROR}, "captured_at": "t3"},
        ],
    }


def _keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from _keys(v)


def assert_redacted(payload):
    keys = set(_keys(payload))
    assert not keys & set(PRIVATE_KEYS), keys & set(PRIVATE_KEYS)
    text = json.dumps(payload)
    for secret in PRIVATE_TEXT:
        assert secret not in text, secret


def assert_progress_fields_kept(data):
    assert data["status"] == "running"
    assert data["agent_statuses"] == {"Market Analyst": "in_progress", "News Analyst": "completed"}
    assert data["current_agent"] == "Market Analyst"
    assert data["current_agents"] == ["Market Analyst"]
    assert [a["id"] for a in data["live_activities"]] == ["7-1", "7-2", "7-3"]
    # The frontend tells activities from trace steps by the "detail" key.
    assert all("detail" in a for a in data["live_activities"][:2])
    assert data["live_activities"][1]["detail"] == "Tool returned data."
    assert [s["kind"] for s in data["live_trace"]] == ["llm_decision", "tool_call", "tool_result"]
    assert data["live_trace"][2]["output_preview"] == "This step failed."


class FakeService:
    def __init__(self, status):
        self.status = status

    def get_analysis_status(self, run_id):
        return self.status


# --- status route -----------------------------------------------------------

def _status_client(monkeypatch, user):
    monkeypatch.setattr(analyses.app_services, "get_analysis_service", lambda: FakeService(_status()))
    app = FastAPI()
    app.include_router(analyses.router)
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


@pytest.mark.parametrize("flag", [False, None, "yes", 1])
def test_status_route_redacts_for_non_admin(monkeypatch, flag):
    body = _status_client(monkeypatch, SimpleNamespace(id=2, is_admin=flag)).get("/api/analyses/7/status").json()
    assert_redacted(body)
    assert_progress_fields_kept(body)
    assert body["reports"] == {"news_report": "News is fine."}


def test_status_route_full_for_admin(monkeypatch):
    body = _status_client(monkeypatch, SimpleNamespace(id=1, is_admin=True)).get("/api/analyses/7/status").json()
    assert body == _status()


# --- WebSocket status frames --------------------------------------------------

class FakeDb:
    def __init__(self, user):
        self.user = user

    def query(self, *_a, **_k):
        return self

    def filter(self, *_a, **_k):
        return self

    def first(self):
        return self.user

    def close(self):
        pass


def _ws_client(monkeypatch, user):
    monkeypatch.setattr(analyses, "active_connections", {})
    monkeypatch.setattr(analyses, "_send_locks", {})
    monkeypatch.setattr(analyses, "_admin_sockets", set())
    monkeypatch.setattr(analyses, "_main_loop", None)
    monkeypatch.setattr(analyses, "decode_token", lambda t: "sub" if t == "good" else None)
    monkeypatch.setattr(analyses, "token_issued_after_password_change", lambda u, t: True)
    monkeypatch.setattr(analyses, "SessionLocal", lambda: FakeDb(user))
    monkeypatch.setattr(analyses.app_services, "get_analysis_service", lambda: FakeService(_status()))
    app = FastAPI()
    app.include_router(analyses.ws_router)
    return TestClient(app)


def _ws_frames(client):
    with client.websocket_connect("/ws/analyses/7?token=good") as ws:
        first = ws.receive_json()
        ws.send_text("get_status")
        second = ws.receive_json()
    return first, second


@pytest.mark.parametrize("flag", [False, "yes"])
def test_websocket_status_frames_redacted_for_non_admin(monkeypatch, flag):
    for frame in _ws_frames(_ws_client(monkeypatch, SimpleNamespace(is_admin=flag))):
        assert frame["type"] == "status"
        assert_redacted(frame)
        assert_progress_fields_kept(frame["data"])


def test_websocket_status_frames_full_for_admin(monkeypatch):
    for frame in _ws_frames(_ws_client(monkeypatch, SimpleNamespace(is_admin=True))):
        assert frame["data"]["live_trace"] == _status()["live_trace"]
        assert frame["data"]["live_activities"] == _status()["live_activities"]


# --- WebSocket progress broadcast ---------------------------------------------

class FakeSocket:
    def __init__(self):
        self.sent = []

    async def send_json(self, message):
        self.sent.append(message)


def test_progress_broadcast_redacts_per_viewer(monkeypatch):
    monkeypatch.setattr(analyses, "active_connections", {})
    monkeypatch.setattr(analyses, "_send_locks", {})
    monkeypatch.setattr(analyses, "_admin_sockets", set())
    admin, user, unknown = FakeSocket(), FakeSocket(), FakeSocket()
    analyses.add_connection("7", admin, is_admin=True)
    analyses.add_connection("7", user, is_admin=False)
    analyses.add_connection("7", unknown)  # no flag: treated as a normal user
    chunk = {"messages": ["RAW-GRAPH-STATE " + PROMPT]}
    frames = analyses.build_progress_frames(chunk, _status())
    asyncio.run(analyses._send_to_viewers("7", frames))

    for sock in (user, unknown):
        (frame,) = sock.sent
        assert frame["type"] == "progress"
        assert_redacted(frame)
        assert_progress_fields_kept(frame["data"])
        assert frame["data"]["reports"] == {"news_report": "News is fine."}

    (full,) = admin.sent
    assert full["data"]["chunk"] == str(chunk)
    assert full["data"]["live_trace"] == _status()["live_trace"]
    assert full["data"]["live_activities"] == _status()["live_activities"]


def test_end_frames_still_reach_non_admins(monkeypatch):
    monkeypatch.setattr(analyses, "active_connections", {})
    monkeypatch.setattr(analyses, "_send_locks", {})
    monkeypatch.setattr(analyses, "_admin_sockets", set())
    user = FakeSocket()
    analyses.add_connection("7", user)
    info = {**_status(), "status": "completed"}
    asyncio.run(analyses._send_to_viewers("7", analyses.build_progress_frames({"type": "completed"}, info)))
    assert [m["type"] for m in user.sent] == ["progress", "completed"]
    assert user.sent[-1]["data"]["status"] == "completed"


def test_removed_socket_loses_admin_mark(monkeypatch):
    monkeypatch.setattr(analyses, "active_connections", {})
    monkeypatch.setattr(analyses, "_send_locks", {})
    monkeypatch.setattr(analyses, "_admin_sockets", set())
    sock = FakeSocket()
    analyses.add_connection("7", sock, is_admin=True)
    analyses.remove_connection("7", sock)
    assert sock not in analyses._admin_sockets
