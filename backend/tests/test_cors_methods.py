"""CORS pre-checks for PATCH routes when the API has its own address.

PATCH /api/me, /api/me/investor-profile, /api/subscriptions/{ticker} and the
API key toggles are called with api.patch from the frontend. On a deploy where
the API is served from a different origin, the browser sends an OPTIONS
pre-check first; if PATCH is missing from the allowed methods it is refused
with "Disallowed CORS method" and the save never happens.
"""
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main
from config import CORS_ORIGINS


def _client():
    # No context manager: entering TestClient runs the app lifespan, which
    # starts background schedulers this test doesn't need.
    return TestClient(main.app)


def _preflight(origin, method="PATCH"):
    return _client().options(
        "/api/me",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "content-type,authorization",
        },
    )


def test_allowed_methods_is_a_fixed_list_with_patch():
    assert "PATCH" in main.CORS_ALLOW_METHODS
    assert "*" not in main.CORS_ALLOW_METHODS


def test_patch_preflight_from_allowed_origin_succeeds():
    origin = CORS_ORIGINS[0]
    resp = _preflight(origin)
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == origin
    assert "PATCH" in resp.headers["access-control-allow-methods"]


def test_patch_preflight_from_unknown_origin_is_refused():
    resp = _preflight("https://evil.example.com")
    assert resp.status_code == 400
    assert "access-control-allow-origin" not in resp.headers


def test_unlisted_method_is_still_refused():
    resp = _preflight(CORS_ORIGINS[0], method="TRACE")
    assert resp.status_code == 400
