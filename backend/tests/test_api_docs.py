import api_docs


def _ws_section():
    text = api_docs.API_DESCRIPTION
    start = text.index("### WebSocket: live analysis progress")
    return text[start : text.index("### SSE: chat stream")]


def test_progress_frame_does_not_promise_chunk():
    section = _ws_section()
    progress_row = next(l for l in section.splitlines() if l.startswith("| `progress`"))
    assert "plus `reports`" in progress_row
    assert "There is no `chunk` field" in progress_row
    assert "string form of the raw step" not in section


def test_live_limits_are_documented():
    section = _ws_section()
    assert "live_trace" in section and "prompts, tool arguments, tool output" in section
    assert "fixed short text" in section
    assert "Tool called." in section and "is reasoning" in section
    assert "/status" in section


def test_rate_limits_are_documented():
    from routers import contact
    from services import login_limiter

    text = api_docs.API_DESCRIPTION
    assert "No published rate limits" not in text
    row = next(l for l in text.splitlines() if l.startswith("| 429"))
    assert login_limiter.LOCKED_MESSAGE in row
    assert "Too many messages sent" in row
    assert f"{login_limiter.MAX_FAILURES_PER_EMAIL} failed tries per email" in text
    assert f"{login_limiter.MAX_FAILURES_PER_IP} per IP" in text
    assert f"in {login_limiter.WINDOW_SECONDS // 60} minutes" in text
    assert "Retry-After" in text and "even the right password is refused" in text
    assert f"{contact.RATE_LIMIT_MAX} messages per IP" in text


def test_429_row_names_every_password_limited_route():
    # T-481 put password change and account deletion behind the login lock; the 429 row
    # once said the lock message came from login only.
    text = api_docs.API_DESCRIPTION
    row = next(l for l in text.splitlines() if l.startswith("| 429"))
    for route in ("POST /api/auth/login", "PATCH /api/me", "DELETE /api/auth/account"):
        assert route in api_docs.PASSWORD_LIMITED_ROUTES
        assert route in row
        assert route in api_docs.RATE_LIMITS_TEXT


def test_every_wait_and_retry_429_lists_retry_after_header():
    # The 429 entry was once built by hand per route, so the Retry-After header
    # could quietly drop out of one of them (T-486 made them share one helper).
    from fastapi import FastAPI
    from routers import me, users

    app = FastAPI()
    app.include_router(users.router)
    app.include_router(me.router)
    paths = app.openapi()["paths"]
    for path, method in (
        ("/api/auth/login", "post"),
        ("/api/auth/register", "post"),
        ("/api/me", "patch"),
        ("/api/auth/account", "delete"),
    ):
        entry = paths[path][method]["responses"]["429"]
        assert entry["headers"]["Retry-After"]["schema"] == {"type": "integer"}, (method, path)
        assert "Retry-After" in entry["description"], (method, path)
