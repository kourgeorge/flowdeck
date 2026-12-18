"""Tests for the redacted public OpenAPI schema (api_docs.py).

Imports the real app and generates its schema once -- costs ~3s, see api_docs.py
for why admin/payment surfaces must never appear here.
"""

import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main
from api_docs import (
    API_DESCRIPTION,
    API_VERSION,
    _admin_gated_operations,
    _optional_auth_operations,
    _collect_schema_refs,
)

SCHEMA = main.app.openapi()


def _operations():
    for path, ops in SCHEMA["paths"].items():
        for method, op in ops.items():
            if method == "parameters":
                continue
            yield path, method, op


def test_no_admin_or_payment_paths_survive():
    leaked = [p for p in SCHEMA["paths"] if p.startswith(("/api/admin", "/api/payments"))]
    assert leaked == []


def test_skill_md_does_not_document_payment_endpoints():
    # Payments are web-app only (PayPal returns to a browser page), so the
    # agent guide must not suggest an API flow that is not public.
    skill = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
    assert "/api/payments/create" not in skill
    assert "/api/payments/execute" not in skill


def test_no_contact_path_survives():
    # No third-party use case, and SKILL.md (the agent-facing guide) never
    # documents it -- it's the marketing site's contact form, not an API.
    assert "/api/contact" not in SCHEMA["paths"]


def test_no_app_internal_paths_survive():
    # Documented in SKILL.md for completeness, but not third-party-usable:
    # the Google OAuth flow redirects through *our* client_id/redirect_uri and
    # back to FRONTEND_URL with a token in the query string, and the config/stats/
    # polymarket-health endpoints exist only to feed our own logged-out homepage
    # or internal vendor monitoring.
    leaked = [
        p
        for p in SCHEMA["paths"]
        if p.startswith(("/api/auth/google", "/api/config/public", "/api/stats", "/api/polymarket/health"))
    ]
    assert leaked == []


def test_no_admin_gated_operation_survives():
    admin_ops = _admin_gated_operations(main.app)
    surviving = [(p, m) for p, m, _ in _operations() if (p, m) in admin_ops]
    assert surviving == []


def test_top_up_and_major_stocks_absent():
    hits = [p for p in SCHEMA["paths"] if "top-up" in p or "major-stocks" in p]
    assert hits == []


def test_no_orphan_component_schemas():
    schemas = SCHEMA["components"]["schemas"]
    reachable = set()
    frontier = set()
    _collect_schema_refs(SCHEMA["paths"], frontier)
    while frontier:
        name = frontier.pop()
        if name in reachable:
            continue
        reachable.add(name)
        body = schemas.get(name)
        if body is not None:
            _collect_schema_refs(body, frontier)
    orphans = set(schemas.keys()) - reachable
    assert orphans == set()


def test_public_surface_size():
    assert len(SCHEMA["paths"]) == 78
    assert sum(len(ops) for ops in SCHEMA["paths"].values()) == 86


def test_optional_and_required_auth_partition():
    optional_ops = _optional_auth_operations(main.app)
    optional = required = 0
    for path, method, op in _operations():
        sec = op.get("security")
        if sec is None:
            continue
        if (path, method) in optional_ops:
            assert sec == [{"HTTPBearer": []}, {}]
            optional += 1
        else:
            assert sec == [{"HTTPBearer": []}]
            required += 1
    assert optional == 7
    assert required == 41


def test_every_public_operation_has_a_description():
    missing = [(p, m) for p, m, op in _operations() if not op.get("description")]
    assert missing == []


def test_api_version_matches_skill_md_frontmatter():
    import re
    from pathlib import Path

    skill_md = Path(__file__).parent.parent / "SKILL.md"
    text = skill_md.read_text()
    match = re.search(r"^version:\s*(\S+)", text, re.MULTILINE)
    assert match is not None
    assert match.group(1) == API_VERSION


def test_key_facts_stay_consistent_with_skill_md():
    """SKILL.md and API_DESCRIPTION are two independent copies of the same facts.

    They drifted before (dfd28bd fixed a 10,000x tokens_used/platform_tokens_used
    conflation); this pins the load-bearing substrings so a future edit to one
    without the other fails loudly instead of silently.
    """
    skill_md = (Path(__file__).parent.parent / "SKILL.md").read_text()

    shared_substrings = [
        "https://flowdeck.biz",
        "fd_live_",
        "platform_tokens_used",
        "started",
        "thinking",
        "tool_call",
        "token",
        "done",
        "error",
    ]
    for substring in shared_substrings:
        assert substring in skill_md, f"missing from SKILL.md: {substring!r}"
        assert substring in API_DESCRIPTION, f"missing from API_DESCRIPTION: {substring!r}"


def _data_api_operations():
    return [(p, m, op) for p, m, op in _operations() if p.startswith("/api/data")]


def _declared_example_keys():
    """example_key strings passed to data_responses(...) in the data_api package source.

    Reading the source rather than the schema: the schema only shows which keys
    resolved to a 200 example, not which keys a route *asked for* (a typo'd key
    silently resolves to no 200 via EXAMPLES.get() -- see api_docs.data_responses).
    """
    import re

    package = Path(__file__).parent.parent / "routers" / "data_api"
    source = "\n".join(p.read_text() for p in sorted(package.glob("*.py")))
    return set(re.findall(r'data_responses\(\s*"(\w+)"', source))


def test_every_data_api_route_has_doc_metadata():
    """Every /api/data operation documents itself with a summary and responses.

    Catches a new endpoint added to data_api.py without a summary/responses --
    the plan's Phase 3 requirement -- rather than silently falling back to FastAPI's
    auto-derived "Data Something" summary.
    """
    ops = _data_api_operations()
    assert len(ops) == 31

    for path, method, op in ops:
        summary = op.get("summary", "")
        assert summary and not summary.startswith("Data "), (path, method, summary)
        assert set(op.get("responses", {})) - {"422"}, f"no documented responses: {path}"


def test_captured_examples_match_declared_keys():
    """Every key in the generated api_docs_examples.py is still referenced by a route.

    A route rename/removal in data_api.py without re-running
    scripts/capture_openapi_examples.py would otherwise leave a stale, silently-unused
    entry in EXAMPLES.
    """
    from api_docs_examples import EXAMPLES

    declared = _declared_example_keys()
    orphaned = set(EXAMPLES) - declared
    assert orphaned == set(), f"captured examples with no matching route: {orphaned}"

    # insider_sentiment (unavailable: no data source, the endpoint always 503s) is
    # declared but never captured; data_responses() tolerates this by omitting
    # its 200 example.
    missing = declared - set(EXAMPLES)
    assert missing <= {"insider_sentiment"}, missing


def test_description_names_session_only_routes_and_403():
    # T-127: these routes refuse API keys; third parties must be told.
    assert "needs a signed-in session" in API_DESCRIPTION
    for route in ("POST /api/api-keys", "DELETE /api/auth/account", "PATCH /api/me"):
        assert route in API_DESCRIPTION
    assert "Signed-in session required" in API_DESCRIPTION


def test_api_docs_mention_missing_usage_billing():
    """Chat bills the reserved hold when the provider sends no usage (T-150/T-151);
    the public docs must say tokens_used can be null and name usage_estimated."""
    import json

    text = json.dumps(main.app.openapi())
    assert "usage_estimated" in text
    assert "CHAT_MAX_PLATFORM_TOKENS" in text


def test_error_table_lists_every_outage_detail():
    """Each outage message the data routes send must be in the public 503 row."""
    from api_docs import (
        EDGAR_UNAVAILABLE_DETAIL,
        GLOBAL_NEWS_UNAVAILABLE_DETAIL,
        QUOTE_PROVIDER_UNAVAILABLE_DETAIL,
    )
    from routers.data_api import REDDIT_UNAVAILABLE_DETAIL
    from routers.polymarket import POLYMARKET_UNAVAILABLE_DETAIL

    for detail in (
        REDDIT_UNAVAILABLE_DETAIL,
        GLOBAL_NEWS_UNAVAILABLE_DETAIL,
        EDGAR_UNAVAILABLE_DETAIL,
        QUOTE_PROVIDER_UNAVAILABLE_DETAIL,
        POLYMARKET_UNAVAILABLE_DETAIL,
    ):
        assert detail in API_DESCRIPTION, f"outage text missing from API_DESCRIPTION: {detail!r}"
    assert "/api/data/reddit-company-social/{ticker}" in API_DESCRIPTION


def _public_example(path, status):
    from api_docs import build_public_openapi

    responses = build_public_openapi(main.app)["paths"][path]["post"]["responses"]
    assert status in responses, f"{path} post has no {status}"
    return responses[status]["content"]["application/json"]["example"]


def test_analysis_start_documents_422_for_other_dates():
    """The route refuses dates other than today with 422 (T-420); the public spec must say so."""
    from routers.analyses import ANALYSIS_DATE_NOT_TODAY

    assert _public_example("/api/analyses/start", "422") == {"detail": ANALYSIS_DATE_NOT_TODAY}


def test_subscribe_documents_limit_409_and_bad_ticker_400():
    from services.subscription_service import SUBSCRIPTION_LIMIT_MESSAGE

    assert _public_example("/api/subscriptions", "409") == {"detail": SUBSCRIPTION_LIMIT_MESSAGE}
    assert "detail" in _public_example("/api/subscriptions", "400")


def _request_body_examples(spec):
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if not isinstance(op, dict):
                continue
            for media in op.get("requestBody", {}).get("content", {}).values():
                if "example" in media:
                    yield path, method, media["example"]
                for name, ex in media.get("examples", {}).items():
                    yield path, f"{method} {name}", ex.get("value")


def test_request_examples_have_no_stale_analysis_date():
    """A fixed analysis_date in an example is refused one day later (today±1 rule, T-476)."""
    from api_docs import build_public_openapi
    from utils.dates import is_analysis_date_today, is_strict_iso_date

    examples = list(_request_body_examples(build_public_openapi(main.app)))
    assert any(p == "/api/analyses/start" for p, _, _ in examples)
    for path, where, value in examples:
        if isinstance(value, dict) and "analysis_date" in value:
            d = value["analysis_date"]
            assert is_strict_iso_date(d) and is_analysis_date_today(d), f"{path} {where}: {d}"


def test_widgets_documents_bad_date_422_and_utc_default():
    """The widgets route answers 422 for a malformed date and defaults to today in UTC (T-477)."""
    from api_docs import WIDGETS_BAD_DATE_DETAIL, build_public_openapi

    op = build_public_openapi(main.app)["paths"]["/api/tickers/widgets"]["get"]
    examples = op["responses"]["422"]["content"]["application/json"]["examples"]
    values = [ex["value"] for ex in examples.values()]
    assert {"detail": WIDGETS_BAD_DATE_DETAIL} in values
    # The shared ticker 422s are still there alongside the new one.
    assert {"too_many", "bad_symbol"} <= set(examples)

    date_param = next(p for p in op["parameters"] if p["name"] == "date")
    assert "UTC" in date_param["description"]
    assert WIDGETS_BAD_DATE_DETAIL in API_DESCRIPTION


def test_send_email_documents_202_404_429_503_and_its_limit():
    """The 202 "may have been sent" answer must be in the public spec, or agents resend (T-522)."""
    from api_docs import (
        RATE_LIMITS_TEXT,
        SEND_EMAIL_RATE_LIMIT_MAX,
        SEND_EMAIL_RATE_LIMIT_WINDOW_SECONDS,
        SEND_EMAIL_RATE_LIMITED_MESSAGE,
        build_public_openapi,
    )
    from routers.digest import SEND_EMAIL_UNKNOWN_MESSAGE

    spec = build_public_openapi(main.app)
    responses = spec["paths"]["/api/digest/briefs/{execution_id}/send-email"]["post"]["responses"]
    for code in ("202", "404", "429", "503"):
        assert code in responses, f"send-email has no {code}"
    accepted = responses["202"]["content"]["application/json"]["example"]
    assert accepted == {"ok": True, "status": "unknown", "message": SEND_EMAIL_UNKNOWN_MESSAGE}
    limited = responses["429"]["content"]["application/json"]["example"]
    assert limited == {"detail": SEND_EMAIL_RATE_LIMITED_MESSAGE}
    assert "Retry-After" in responses["429"]["headers"]

    bullet = next(line for line in RATE_LIMITS_TEXT.splitlines() if "send-email" in line)
    assert f"{SEND_EMAIL_RATE_LIMIT_MAX} sends" in bullet
    assert f"{SEND_EMAIL_RATE_LIMIT_WINDOW_SECONDS // 60} minutes" in bullet
    assert RATE_LIMITS_TEXT in spec["info"]["description"]
    row = next(line for line in API_DESCRIPTION.splitlines() if line.startswith("| 429 "))
    assert SEND_EMAIL_RATE_LIMITED_MESSAGE in row


def test_409_row_lists_brief_and_account_delete_conflicts():
    from routers.digest import DELETE_BRIEF_RUNNING_DETAIL
    from services.admin_actions import OWN_ACCOUNT_RUNNING_ANALYSIS_MESSAGE

    row = next(l for l in API_DESCRIPTION.splitlines() if l.startswith("| 409 |"))
    assert DELETE_BRIEF_RUNNING_DETAIL in row
    assert OWN_ACCOUNT_RUNNING_ANALYSIS_MESSAGE in row


def test_chat_docs_price_by_llm_tokens_and_list_capacity_503():
    from api_docs import build_public_openapi
    from services.chat_turn_service import CAPACITY_FULL_MESSAGE

    op = build_public_openapi(main.app)["paths"]["/api/chat"]["post"]
    description = op["description"]
    assert "trajectory" not in description
    assert "LLM tokens" in description
    assert "503" in op["responses"]
    assert "Retry-After" in op["responses"]["503"]["headers"]

    row = next(l for l in API_DESCRIPTION.splitlines() if l.startswith("| 503 |"))
    assert CAPACITY_FULL_MESSAGE in row
    assert "`POST /api/chat/stream`" in row


def test_chat_stream_docs_list_capacity_503():
    from api_docs import build_public_openapi

    op = build_public_openapi(main.app)["paths"]["/api/chat/stream"]["post"]
    assert "Retry-After" in op["responses"]["503"]["headers"]
    assert "503" in op["description"]
