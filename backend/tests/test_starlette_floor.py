"""Guard the starlette/fastapi versions chosen for the security advisories (T-166).

starlette < 1.3.1 has open advisories (Range header DoS, multipart limits, Host
header, form() limits, path validation). fastapi must also stay below 0.137: from
0.137 on include_router() nests routes in _IncludedRouter, which hides admin routes
from api_docs._admin_gated_operations and would leak them into the public schema.
"""

from importlib.metadata import version

from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute


def _tuple(v: str):
    return tuple(int(p) for p in v.split(".")[:3] if p.isdigit())


def test_starlette_is_past_the_advisories():
    assert _tuple(version("starlette")) >= (1, 3, 1)


def test_included_routes_stay_flat_for_openapi_redaction():
    app = FastAPI()
    router = APIRouter()

    @router.get("/x")
    def x():
        return {}

    app.include_router(router)
    assert any(isinstance(r, APIRoute) and r.path == "/x" for r in app.routes)
