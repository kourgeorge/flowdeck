"""Public OpenAPI schema: redaction, component pruning, and doc-site prose.

Serves the app's real OpenAPI schema with admin/payment operations removed, so
`GET /api/openapi.json` and the Scalar page at `GET /api/docs` (wired in `main.py`)
never leak internal surfaces. Prose in ``API_DESCRIPTION`` is lifted from
``SKILL.md`` (the file an external agent actually reads) rather than written
fresh, so the two don't drift the way ``SKILL.md``, the old hand-written
frontend docs page, and ``docs/API_KEY_AUTHENTICATION.md`` had.
"""

import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from fastapi import FastAPI, HTTPException
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

from auth import get_current_admin_user, get_current_user, get_current_user_optional
from routers.contact import (
    RATE_LIMIT_MAX as CONTACT_MAX,
    RATE_LIMIT_WINDOW_SECONDS as CONTACT_WINDOW,
    RATE_LIMITED_MESSAGE as CONTACT_LOCKED_MESSAGE,
)
from routers.users import (
    REGISTER_RATE_LIMIT_MAX,
    REGISTER_RATE_LIMIT_WINDOW_SECONDS,
    REGISTER_RATE_LIMITED_MESSAGE,
)
from services import login_limiter

# Mirrors SKILL.md's frontmatter `version` -- SKILL.md is not read at import time
# (that would crash the container if it's ever missing, per the Docker bug this
# change fixes separately), so the two are asserted equal in a test instead.
API_VERSION = "2.0.0"

# Prefixes that can't be derived from the dependency graph -- none of these
# depend on get_current_admin_user, they're just not third-party-usable:
#   /api/payments        internal billing, not public at all
#   /api/contact          marketing site's contact form; SKILL.md never mentions it
#   /api/auth/google      redirects to Google using *our* client_id/redirect_uri, and
#                          the callback lands back on FRONTEND_URL with a token in the
#                          query string -- a browser login button, not something a
#                          third-party caller can use programmatically. Prefix also
#                          catches /api/auth/google/callback.
#   /api/config/public    preview tickers for our own logged-out homepage; not
#                          ticker/financial data of any use to a third party
#   /api/stats            platform-wide vanity counters for the homepage, same reasoning
#   /api/polymarket/health  liveness of our internal Polymarket integration, not data
#                          a third party would call for (use /api/health for API liveness)
REDACTED_PATH_PREFIXES: Tuple[str, ...] = (
    "/api/payments",
    "/api/contact",
    "/api/auth/google",
    "/api/config/public",
    "/api/stats",
    "/api/polymarket/health",
)

API_CONTACT = {"name": "Flowdeck", "url": "https://flowdeck.biz"}
API_LICENSE = {"name": "Proprietary"}

# Sidebar order. routers/data_api.py's 31 endpoints are split across the six
# "Data API" groups below rather than one flat tag, per each sub-router's own
# tags=[...] in that file.
OPENAPI_TAGS: List[Dict[str, str]] = [
    {"name": "Platform", "description": "Health, root, and platform-wide stats. No authentication."},
    {"name": "Authentication", "description": "Register, log in, Google OAuth, and account deletion."},
    {"name": "Account", "description": "Profile, balance, and investor-profile settings."},
    {"name": "Tokens", "description": "Token balance, transaction history, and usage breakdowns."},
    {"name": "API Keys", "description": "Create and manage `fd_live_...` API keys for programmatic access."},
    {"name": "Market Data", "description": "Quotes, treasury rates, market movers, and market overview."},
    {"name": "Fundamentals", "description": "Company profiles, extended metrics, financial statements and charts."},
    {"name": "News", "description": "Ticker and global news, plus Reddit social feeds."},
    {"name": "Event Signals", "description": "Insider activity, insider sentiment, and deterministic event scores."},
    {"name": "SEC Filings", "description": "EDGAR filing listings and extracted/raw filing content."},
    {"name": "Reports", "description": "Analysis report access for one or more tickers. Requires authentication."},
    {"name": "Ticker Pages", "description": "Full ticker page data and widget batches."},
    {"name": "Analyses", "description": "Start and poll multi-agent AI analyses."},
    {"name": "Chat", "description": "Conversational AI analyst, streaming and non-streaming."},
    {"name": "Digests", "description": "Daily/weekly narrative briefs and their schedules."},
    {"name": "Subscriptions", "description": "Watchlist of tickers for digests and event monitoring."},
    {"name": "Prediction Markets", "description": "Polymarket prediction markets and their probabilities for tickers (no computed sentiment)."},
    {"name": "Share Links", "description": "Public, auth-free views of shared reports and digests."},
]

# Cap on the comma-separated `tickers=` routes in routers/tickers.py. Those are public,
# and with no cap one logged-out request with thousands of symbols fanned out to
# thousands of Yahoo calls (T-319).
TICKER_LIST_MAX = 100
# Cap on the news batch routes and POST /api/data/reports/batch. They used to keep
# the first 50 and answer 200, so ticker 51+ was silently missing (T-508).
BATCH_TICKER_MAX = 50

# The one ticker-symbol rule for /api/analyses/start, subscriptions and the ticker list
# routes. It used to be copied in each router; if they drift, users could subscribe to
# tickers they can't analyse. Callers upper-case before checking.
TICKER_PATTERN = r"[A-Z0-9.^=-]{1,32}"
TICKER_RE = re.compile(TICKER_PATTERN)


def is_valid_ticker(ticker: str) -> bool:
    """True when the whole (already upper-cased) string matches TICKER_PATTERN."""
    return TICKER_RE.fullmatch(ticker) is not None


# GET /api/tickers/widgets refuses a malformed `date=` (T-477). Defined here, not in the
# router, because the error table in API_DESCRIPTION below quotes it too.
WIDGETS_BAD_DATE_DETAIL = "date must be YYYY-MM-DD"

# "Email this brief" limit (T-519). Defined here, not in routers/digest.py, because the
# rate-limit text and 429 row below quote it, and importing routers.digest from here would
# loop back through routers.schedule, which imports this module.
SEND_EMAIL_RATE_LIMIT_MAX = 5
SEND_EMAIL_RATE_LIMIT_WINDOW_SECONDS = 600
SEND_EMAIL_RATE_LIMITED_MESSAGE = (
    f"You've emailed {SEND_EMAIL_RATE_LIMIT_MAX} briefs in the last "
    f"{SEND_EMAIL_RATE_LIMIT_WINDOW_SECONDS // 60} minutes. Please wait a few minutes and try again."
)
SEND_EMAIL_ROUTE = "POST /api/digest/briefs/{execution_id}/send-email"

# GET /api/digest makes new briefs only for today (T-553): the agent always feeds in
# today's live quotes and movers, so a brief for another day mixed two days. Here
# for the same import-loop reason as the send-email text above.
DIGEST_TODAY_ONLY_DETAIL = (
    "Briefs can only be made for today; read older briefs from /api/digest/history"
)
DIGEST_GET_RESPONSES: Dict[Union[int, str], Dict[str, Any]] = {
    400: {
        "description": "Bad date or timezone; nothing is charged",
        "content": {
            "application/json": {
                "examples": {
                    "not_today": {
                        "summary": "Date is not today (one day either side is allowed)",
                        "value": {"detail": DIGEST_TODAY_ONLY_DETAIL},
                    },
                    "bad_date": {
                        "summary": "Not a real YYYY-MM-DD date",
                        "value": {"detail": "Invalid date, expected a real date as YYYY-MM-DD"},
                    },
                }
            }
        },
    }
}


_QUOTED_DIGEST_TODAY_ONLY = '"' + DIGEST_TODAY_ONLY_DETAIL + '"'
# Copied, not imported: routers.digest imports this module, so importing it back is circular.
# test_409_row_lists_brief_and_account_delete_conflicts fails if these drift from the real constants.
_QUOTED_BRIEF_RUNNING = '"This brief is still being made. Wait for it to finish, then delete it."'
_QUOTED_ACCOUNT_RUNNING = '"One of your analyses is still running. Wait for it to finish, then delete your account."'
_QUOTED_LOGIN_LOCK = '"' + login_limiter.LOCKED_MESSAGE + '"'
_QUOTED_CONTACT_LOCK = '"' + CONTACT_LOCKED_MESSAGE + '"'
_QUOTED_WIDGETS_BAD_DATE = '"' + WIDGETS_BAD_DATE_DETAIL + '"'
_QUOTED_SEND_EMAIL_LOCK = '"' + SEND_EMAIL_RATE_LIMITED_MESSAGE + '"'
_QUOTED_REGISTER_LOCK = '"' + REGISTER_RATE_LIMITED_MESSAGE + '"'

# Every route whose wrong passwords feed the shared login lock (T-481). Both the rate-limit
# text and the 429 error row are built from this, so adding a route here updates both.
PASSWORD_LIMITED_ROUTES = (
    "POST /api/auth/login",
    "PATCH /api/me",
    "DELETE /api/auth/account",
)
_PASSWORD_LIMITED_LIST = ", ".join("`" + r + "`" for r in PASSWORD_LIMITED_ROUTES)

RATE_LIMITS_TEXT = (
    "Normal API calls have no per-request limit. Your spending is capped by your token balance "
    "instead (see above).\n\n"
    "These routes do limit repeated requests:\n\n"
    f"- Wrong passwords on {_PASSWORD_LIMITED_LIST} (`PATCH /api/me` only when it checks "
    f"`current_password`) share one count: {login_limiter.MAX_FAILURES_PER_EMAIL} failed tries per email "
    f"or {login_limiter.MAX_FAILURES_PER_IP} per IP address in {login_limiter.WINDOW_SECONDS // 60} "
    "minutes. After that each of them returns `429` with a `Retry-After` header (seconds to wait). "
    "While locked, even the right password is refused, and a password change or account deletion "
    "is not done.\n"
    f"- `POST /api/contact` allows {CONTACT_MAX} messages per IP address every "
    f"{CONTACT_WINDOW // 60} minutes, then returns `429`.\n"
    f"- `POST /api/auth/register` allows {REGISTER_RATE_LIMIT_MAX} new accounts per IP address every "
    f"{REGISTER_RATE_LIMIT_WINDOW_SECONDS // 60} minutes, then returns `429` with a `Retry-After` "
    "header. Only sign-ups that create an account count; a refused password or an email that is "
    "already registered does not. Google sign-in is not limited this way.\n"
    f"- `{SEND_EMAIL_ROUTE}` allows {SEND_EMAIL_RATE_LIMIT_MAX} sends per user every "
    f"{SEND_EMAIL_RATE_LIMIT_WINDOW_SECONDS // 60} minutes, then returns `429` with a `Retry-After` "
    "header. A `202` (\"may have been sent\") counts as a send; tries that sent nothing do not.\n\n"
    "Still back off on 5xx rather than assuming a specific ceiling."
)

API_DESCRIPTION = """
Flowdeck is an AI-powered ticker analysis platform for agents. This reference covers every
public and mixed-access endpoint. For a copy-pasteable, always-current agent walkthrough
(including a full curl-based flow), fetch `GET /api/SKILL.md` directly -- it's the file an
external agent is expected to read before calling this API.

## What Flowdeck is

- **Multi-agent AI analysis** -- BUY/SELL/HOLD recommendations from six selectable analysts
- **Conversational AI Analyst** -- persisted chat sessions, SSE streaming, tool visibility
- **Comprehensive market data** -- quotes, fundamentals, news, SEC filings, technical indicators
- **Deterministic event signals** -- price/volume/technical/insider/earnings events with a comparable score
- **Daily & weekly digests** -- narrative briefs with schedules and email delivery
- **Prediction markets** -- relevant Polymarket markets per ticker (probabilities and volume; no overall sentiment is computed)

Token economy, API key management, and share links are covered in their own sections below.

## Base URL

`https://flowdeck.biz`. Re-fetch `GET /api/SKILL.md` periodically -- it's the guide agents are
told to check for new endpoints or behavior changes.

## Security

- **Never send your JWT (`access_token`) or credentials to any domain other than your Flowdeck instance.**
- Use the API only for Flowdeck; do not expose tokens in logs or to third parties.

## Authentication

Two credential types, both sent as `Authorization: Bearer <token>`. Most routes accept either.

- **JWT** -- returned by `POST /api/auth/register` or `/api/auth/login` as `access_token`.
  HS256, expires after 7 days (or earlier, when the password is changed -- see below), the subject (`sub`) is an opaque identifier. Do not parse it. Use `user_id` from the login response instead.
- **API key** -- created via `POST /api/api-keys`, shown once as `fd_live_` followed by 43
  URL-safe base64 characters (51 characters total). Use it like a JWT on the same
  header -- not `X-API-Key`. It does not work on the analysis WebSocket, which takes a JWT only.

### Routes that need a signed-in session

A few routes change who can sign in, so they accept a login JWT only. Called with an API key they
return `403 {"detail": "This action needs a signed-in session. API keys cannot be used to manage
API keys, the account, or admin account changes."}`. They are: `POST /api/api-keys`,
`DELETE /api/api-keys/{key_id}`, `PATCH /api/api-keys/{key_id}/activate`,
`DELETE /api/auth/account`, and `PATCH /api/me`. Log in and use the JWT for these.

Changing the password with `PATCH /api/me` signs out every JWT made before the change, including
the one that sent the request: those get `401` afterwards. The reply carries a fresh `access_token`;
switch to it. API keys keep working. A name-only change returns `"access_token": null`.

### Why a 401 is ambiguous

A missing `Authorization` header, an expired JWT, a revoked API key, and a malformed key all
return the identical `401 {"detail": "Not authenticated"}`. There's no way to tell them apart
from the response -- re-authenticate (re-login or re-issue a key) rather than branching on the
error message. A login JWT made before a password change also gets this `401` -- see the
password-change note above and switch to the `access_token` that `PATCH /api/me` returned.

### Optional auth

A few endpoints (ticker pages, prediction-market lookups) accept a token without requiring one.
Passing one enriches the response (e.g. records a view that pays the report's author) but an
unauthenticated call still succeeds. These are marked "optional" in the reference below.

### Admin surfaces

Endpoints gated on admin status return `403 {"detail": "Admin access required"}` for non-admin
callers and are not documented here -- they aren't part of the public surface. One exception
worth knowing about even though it isn't listed: `POST /api/tokens/top-up` exists but is
admin-only, so agents can't self-serve additional balance. Rely on the initial balance, view
rewards, or a human top-up.

## Token economy

| Event | Effect |
|-------|--------|
| Registration | **+1000** tokens |
| Start analysis | **-200** tokens per run (refunded if it merges into an already-running run) |
| Generate digest | **-20** tokens per new brief, including scheduled ones; `GET /api/digest` returns an existing brief with the same options free (`fresh=true` forces a new one) |
| Chat turn | Variable, minimum 1 token |
| Someone views your report | **+1** token per unique view, up to 400 per report within 14 days |
| Reading reports / data / history | Free |

**Chat conversion:** platform tokens are LLM tokens divided by a fixed ratio (currently 10,000
LLM tokens per platform token), rounded up, floor 1. A turn reporting `tokens_used: 48213`
deducts `platform_tokens_used: 5`. **Budget against `platform_tokens_used`, not `tokens_used`**
-- confusing the two misbudgets by about four orders of magnitude.

If the provider reports no usage, `tokens_used` is `null`, `usage_estimated` is `true`, and the
turn is charged the reserved hold instead (up to `CHAT_MAX_PLATFORM_TOKENS`, default 20).

Any charged operation returns `402` with a message naming the required amount when the balance
is insufficient.

## Rate limits

""" + RATE_LIMITS_TEXT + """

## Errors

| Status | Meaning | Example detail |
|--------|---------|-----------------|
| 400 | Bad request | `"Ticker is required"` (or invalid JSON); `""" + _QUOTED_DIGEST_TODAY_ONLY + """` (`GET /api/digest` with a `date` that is not today in the request's `timezone`, one day either side allowed; nothing charged) |
| 401 | Not authenticated | `"Not authenticated"` -- see above, cause is ambiguous |
| 402 | Insufficient token balance | `"Insufficient token balance. Need 200 tokens to create a report."` |
| 403 | Admin access required | `"Admin access required"` |
| 403 | Signed-in session required (API key used on a session-only route) | `"This action needs a signed-in session. ..."` |
| 404 | Ticker or resource not found | `"Ticker 'ZZZZ' not found. Check the symbol and try again."` |
| 409 | Conflict with something already there or still running; nothing is charged | `"A turn is already running in this session"` (`POST /api/chat`, `POST /api/chat/stream`: a session runs one turn at a time) or `"Wait for the running turn to finish before deleting this session"` (`DELETE /api/chat/sessions/{session_id}`) -- poll `GET /api/chat/turns/{turn_id}` until it ends, then retry; """ + _QUOTED_BRIEF_RUNNING + """ (`DELETE /api/digest/briefs/{execution_id}`) or """ + _QUOTED_ACCOUNT_RUNNING + """ (`DELETE /api/auth/account`) -- wait, then retry; `"Email already registered"` (`POST /api/auth/register`); `"You can follow up to 20 stocks. Remove one to add another."` (`POST /api/subscriptions`); `"Your brief for this day is still being made. Try again in a minute."` (`GET /api/digest`, with `Retry-After`) |
| 422 | Invalid input | `"Invalid ticker symbol: '<SCRIPT>'"` or `"At most 100 tickers per request"` -- the `tickers=` list on `/api/tickers/widgets`, `/api/tickers/event-summaries` and `/api/tickers/events-batch` takes at most 100 symbols after removing blanks and repeats, each matching `""" + TICKER_PATTERN + """` (case-insensitive); send larger lists in chunks of 100. `/api/data/news/batch`, `/api/data/news/batch/stream` and `POST /api/data/reports/batch` follow the same rule with a cap of 50 (`"At most 50 tickers per request"`). `/api/tickers/widgets` also answers `""" + _QUOTED_WIDGETS_BAD_DATE + """` when `date=` is not a real `YYYY-MM-DD` date |
| 429 | Too many tries (password lock, contact form limit, sign-up limit or "Email this brief" limit); wait `Retry-After` seconds | `""" + _QUOTED_LOGIN_LOCK + """` (wrong passwords on """ + _PASSWORD_LIMITED_LIST + """), `""" + _QUOTED_CONTACT_LOCK + """` (contact), `""" + _QUOTED_REGISTER_LOCK + """` (`POST /api/auth/register`, """ + str(REGISTER_RATE_LIMIT_MAX) + """ new accounts per IP per """ + str(REGISTER_RATE_LIMIT_WINDOW_SECONDS // 60) + """ minutes) or `""" + _QUOTED_SEND_EMAIL_LOCK + """` (`""" + SEND_EMAIL_ROUTE + """`) |
| 500 | Server-side failure | e.g. analysis pipeline failed to start |
| 503 | Upstream data source unavailable, so it is **not** a "not found" or "no data"; retry after `Retry-After` seconds. Either the market data provider is down (we could not check the ticker or fetch its data, e.g. fundamentals, financial statements, financial charts, analyst recommendations, insider transactions, company profile, extended info, fund info, company officers, similar tickers, price history from `/api/data/ticker-data/{ticker}` and `/api/data/historical/{ticker}`, technical indicators from `/api/data/indicators/{ticker}`, market movers from `/api/data/market-movers`, the market overview from `/api/data/market-overview` and `/api/data/market-overview/section` when no price at all came back), or every global news source failed (`/api/data/global-news`; a source that answers with no matching articles is still a 200), or Polymarket is down (`/api/polymarket/markets/relevant/{ticker}`, `/markets/trending`, `/market/{market_id}` and `/market/{market_id}/history`; there a 404 still means the market ID is unknown), or SEC EDGAR is down (`/api/data/edgar-filings/{ticker}` and `/api/data/edgar-filing-content/{ticker}`; a ticker that really is not an SEC filer still answers 200 with `error: "Ticker not found in SEC EDGAR"`), or Reddit is down (`/api/data/reddit-company-social/{ticker}`; the Reddit keys are missing or every subreddit failed; subreddits that answer with no posts still give a 200 with empty data). Also when every chat slot is busy (`POST /api/chat` and `POST /api/chat/stream`, `Retry-After: 15`; nothing is charged; for the stream the 503 comes before any event is sent) | `"Chat capacity is full; reserved tokens were released."`, `"Market data provider unavailable, try again shortly"`, `"Global news is temporarily unavailable, try again shortly"`, `"Polymarket data temporarily unavailable"`, `"SEC EDGAR temporarily unavailable, try again shortly"` or `"Reddit is temporarily unavailable, try again shortly"` |
| 504 | Upstream section timed out | retry with a smaller `limit` or a shorter `range` |

## Streaming surfaces

Three endpoints don't fit a request/response schema and are described here rather than on the
operation itself, since OpenAPI can't express any of them.

### WebSocket: live analysis progress

`WS /ws/analyses/{analysis_run_id}?token=YOUR_ACCESS_TOKEN`

Connect after starting an analysis. Any number of clients can watch the same run; each gets
every frame. Frames are JSON objects with a top-level `type`.

What non-admin accounts (every API user) see in `status` and `progress` frames is a cut-down
view. `live_trace` steps leave out prompts, tool arguments, tool output and token usage; they
have the same shape as the steps in a saved report. Each item in `live_activities` has a
`detail` that is only a fixed short text (`Tool called.`, `Tool returned data.`,
`Tool failed.`; reasoning items say `<agent> is reasoning`), never the real tool input or
output. `reports` follow the same non-admin shape as saved reports. The same limits apply to
`GET /api/analyses/{analysis_run_id}/status`.

| `type` | When | `data` |
|--------|------|--------|
| `status` | Right after connecting, and in reply to sending the text `get_status` | `status`, `ticker`, `date`, `agent_statuses`, `current_agent(s)`, `live_activities`, `live_trace` |
| `progress` | Each step of the run, and once more as it ends | the same fields plus `reports`. There is no `chunk` field |
| `completed` | Once, when the report is saved | `analysis_run_id`, `ticker`, `date`, `status: "completed"` |
| `failed` | Once, if the run fails or is cancelled | `analysis_run_id`, `ticker`, `date`, `status` (`"failed"` or `"cancelled"`), `error` |
| `pong` | In reply to sending the text `ping` | none |
| `error` | In reply to `get_status` when the run isn't found | none; carries `message` instead |

A `completed` or `failed` frame is only sent to clients connected when the run ends. If you
connect late, check `status` in the first `status` frame (`completed` or `error` means the run
is already over). **JWT only** -- the `token` query parameter is decoded as a
JWT; an `fd_live_...` API key is not accepted here (WebSockets can't set an `Authorization`
header, and there's no separate API-key check on this path). The connection closes with code
**4001** if the token is missing or invalid.

### SSE: chat stream

`POST /api/chat/stream` responds `text/event-stream`, one `data: {json}\\n\\n` per event. Event
`type` values, in the order they can appear:

- `started` -- first event: `turn_id`, `session_id`, `status`.
- `thinking` -- `content`: a short status note.
- `tool_call` -- `name`, `input`, `output` (text; output is cut to 2000 characters).
- `chart` -- `spec`: a chart definition to draw.
- `skill_start` -- `name`: a saved multi-step workflow (skill) began.
- `skill_step` -- `skill`, `tool`, `input`, `output`, `ok`: one step of the skill finished.
- `skill_done` -- `name`, `steps`: the skill finished.
- `token` -- `content`: incremental text.
- `done` -- stream finished, tokens deducted: `turn_id`, `session_id`, `tokens_used`
  (`null` if the provider sent no usage), `platform_tokens_used`, `usage_estimated`, `balance`, `tools_called`, `follow_up_questions`, `llm_usage`, `charts`, `content`.
- `error` -- `turn_id`, `content`.

Charts arrive as `chart` events. The assistant writes each chart as a `CHART_JSON:{...}` line in its
reply; the server sends a `chart` event once that line is complete. The line itself is also streamed
as `token` text, so if you see a `CHART_JSON:{...}` line there, treat it as a chart too. The
`done` event's `content` is the clean reply: the `CHART_JSON` and `FOLLOW_UP_JSON` lines are removed,
the same as in `POST /api/chat`'s `reply` and the saved session history. `charts` lists the turn's
charts (`null` when none).

### NDJSON: batch news stream

`GET /api/data/news/batch/stream` responds `application/x-ndjson` -- one JSON object per line,
**no `data:` prefix**, as each ticker's news lands. The final line carries `"completed": true`.
Up to 50 tickers.

## Recommended flow

1. Register or log in, or create an API key for long-running programmatic access.
2. Do free research first: `GET /api/data/quote/{ticker}`, `/api/data/events/{ticker}`, and
   `GET /api/data/reports/{ticker}` (an existing report costs nothing to read).
3. Only spend the 200 tokens on `POST /api/analyses/start` if the existing report is stale or
   missing -- check `days_ago` on `investment_plan` and the event score first.
4. Poll `GET /api/analyses/{analysis_run_id}/status`, or subscribe over the WebSocket above.
   Both show a filtered live view: no prompts, tool arguments or tool output, and each
   activity `detail` is a fixed short text.
5. Read the finished report's `investment_plan` for the headline recommendation
   (`recommendation`, `confidence`, `days_ago`). `final_trade_decision` only appears on old runs.

Each analyst maps to one report key -- note in particular that `social` produces
`sentiment_report`, **not** `news_report`.
"""


# Shared error-response bodies for the `responses=` docs on data endpoints below.
# Exact strings, copied from the routers that actually raise them -- so the reference
# never shows an error message a caller won't actually see.
ERR_401: Dict[str, Any] = {"detail": "Not authenticated"}
ERR_402: Dict[str, Any] = {
    "detail": "Insufficient token balance. Need 200 tokens to create a report."
}
ERR_404_TICKER: Dict[str, Any] = {
    "detail": "Ticker 'ZZZZ' not found. Check the symbol and try again."
}
# Sent instead of the 404 above when the quote provider (Yahoo) itself is down: during an
# outage every symbol, AAPL included, used to come back "not found" and callers gave up (T-203).
QUOTE_PROVIDER_UNAVAILABLE_DETAIL = "Market data provider unavailable, try again shortly"
ERR_503_PROVIDER: Dict[str, Any] = {"detail": QUOTE_PROVIDER_UNAVAILABLE_DETAIL}
# Endpoints with no ticker (so no 404) that still answer the provider 503: empty
# movers lists as a 200 read as "no movers today" during a Yahoo outage (T-282).
# Same for an overview with every price blank, which reads as "no prices" (T-290).
# Global news too: with every news source failing it was a bare 500 (T-308).
_PROVIDER_503_NO_TICKER = frozenset({"market_movers", "market_overview", "market_overview_section", "global_news"})
# Global news is not served by the quote provider, so its 503 names news, not market data.
GLOBAL_NEWS_UNAVAILABLE_DETAIL = "Global news is temporarily unavailable, try again shortly"
ERR_503_GLOBAL_NEWS: Dict[str, Any] = {"detail": GLOBAL_NEWS_UNAVAILABLE_DETAIL}
_NO_TICKER_503_EXAMPLES: Dict[str, Dict[str, Any]] = {"global_news": ERR_503_GLOBAL_NEWS}
# Retry-After so every 503 says when to come back; a provider blip usually clears faster
# than a full analysis queue (60s), hence 30 (T-206).
QUOTE_PROVIDER_RETRY_AFTER_SEC = 30


# 422 bodies for the comma-separated `tickers=` routes in routers/tickers.py. Strings
# match routers/tickers.py:_parse_ticker_list.
ERR_422_TOO_MANY_TICKERS: Dict[str, Any] = {"detail": f"At most {TICKER_LIST_MAX} tickers per request"}
ERR_422_BAD_TICKER: Dict[str, Any] = {"detail": "Invalid ticker symbol: '<SCRIPT>'"}
TICKER_LIST_RESPONSES: Dict[Union[int, str], Dict[str, Any]] = {
    422: {
        "description": (
            f"More than {TICKER_LIST_MAX} distinct tickers, or a symbol that does not match "
            f"{TICKER_PATTERN}. Blank items and repeats are dropped before counting."
        ),
        "content": {
            "application/json": {
                "examples": {
                    "too_many": {"summary": "Too many tickers", "value": ERR_422_TOO_MANY_TICKERS},
                    "bad_symbol": {"summary": "Invalid symbol", "value": ERR_422_BAD_TICKER},
                }
            }
        },
    },
}

# Same 422s for the /api/data batch routes, with their lower cap of BATCH_TICKER_MAX.
ERR_422_TOO_MANY_BATCH_TICKERS: Dict[str, Any] = {"detail": f"At most {BATCH_TICKER_MAX} tickers per request"}
BATCH_TICKER_RESPONSES: Dict[Union[int, str], Dict[str, Any]] = {
    422: {
        "description": (
            f"More than {BATCH_TICKER_MAX} distinct tickers, or a symbol that does not match "
            f"{TICKER_PATTERN}. Blank items and repeats are dropped before counting."
        ),
        "content": {
            "application/json": {
                "examples": {
                    "too_many": {"summary": "Too many tickers", "value": ERR_422_TOO_MANY_BATCH_TICKERS},
                    "bad_symbol": {"summary": "Invalid symbol", "value": ERR_422_BAD_TICKER},
                }
            }
        },
    },
}

# The widgets route has the ticker 422s plus its own bad-date one (T-477). Built from
# TICKER_LIST_RESPONSES so the shared ticker examples can't drift between the routes.
_TICKER_422 = TICKER_LIST_RESPONSES[422]
WIDGETS_RESPONSES: Dict[Union[int, str], Dict[str, Any]] = {
    422: {
        "description": (
            _TICKER_422["description"]
            + " Also when `date` is not a real YYYY-MM-DD date."
        ),
        "content": {
            "application/json": {
                "examples": {
                    **_TICKER_422["content"]["application/json"]["examples"],
                    "bad_date": {
                        "summary": "Malformed date",
                        "value": {"detail": WIDGETS_BAD_DATE_DETAIL},
                    },
                }
            }
        },
    },
}


def upstream_unavailable_error(detail: str) -> HTTPException:
    """A retryable 503 with Retry-After, for any upstream data source that is down."""
    return HTTPException(
        status_code=503,
        detail=detail,
        headers={"Retry-After": str(QUOTE_PROVIDER_RETRY_AFTER_SEC)},
    )


def quote_provider_unavailable_error() -> HTTPException:
    """The 503 every endpoint raises when the quote provider is down (T-203, T-206)."""
    return upstream_unavailable_error(QUOTE_PROVIDER_UNAVAILABLE_DETAIL)


# sec.gov down: the EDGAR routes used to answer 200 with "Ticker not found in SEC EDGAR",
# which reads as "this company does not file with the SEC" (T-283).
EDGAR_UNAVAILABLE_DETAIL = "SEC EDGAR temporarily unavailable, try again shortly"
ERR_503_EDGAR: Dict[str, Any] = {"detail": EDGAR_UNAVAILABLE_DETAIL}


def global_news_unavailable_error() -> HTTPException:
    """The 503 /api/data/global-news raises when every news source failed (T-308)."""
    return upstream_unavailable_error(GLOBAL_NEWS_UNAVAILABLE_DETAIL)


def edgar_unavailable_error() -> HTTPException:
    """The 503 the EDGAR routes raise when sec.gov could not be reached (T-283)."""
    return upstream_unavailable_error(EDGAR_UNAVAILABLE_DETAIL)


# 503 docs for the EDGAR routes: either the quote check (Yahoo) or sec.gov can be down.
EDGAR_503_RESPONSES: Dict[Union[int, str], Dict[str, Any]] = {
    503: {
        "content": {
            "application/json": {
                "examples": {
                    "edgar_down": {"summary": "SEC EDGAR unavailable", "value": ERR_503_EDGAR},
                    "provider_down": {
                        "summary": "Market data provider unavailable",
                        "value": ERR_503_PROVIDER,
                    },
                }
            }
        }
    }
}


ERR_400_REPORT_DATE: Dict[str, Any] = {
    "detail": "Invalid date '2026-13-45'. Use YYYY-MM-DD or a numeric analysis_run_id."
}
ERR_404_REPORT_RUN: Dict[str, Any] = {
    "detail": "No report found for AAPL matching '2026-01-01'. "
    "See /api/data/reports/AAPL/dates for available runs."
}
ERR_504_SECTION: Dict[str, Any] = {
    "detail": "Market overview section request timed out after 90s. Try a different range or retry."
}


# Hand-written 200 examples for cases a real capture rarely hits. They sit here, not in
# the generated api_docs_examples.py, so a re-capture doesn't wipe them out.
EXTRA_200_EXAMPLES: Dict[str, Dict[str, Dict[str, Any]]] = {
    # Since T-503 the list says when a capped form was cut, so "N filings since
    # date X" on a heavy 6-K filer is not read as exact when it is really the cap.
    "edgar_filings": {
        "truncated": {
            "summary": "6-K list cut at its cap",
            "description": (
                "Only the newest 20 6-K filings are listed. When a company has more, the "
                "answer has `truncated_forms`, mapping each cut form to the filing date of "
                "the oldest one kept. Older filings of that form exist but are not in the "
                "list, so do not count the list as every filing since a date on or before "
                "that one. `truncated_forms` is left out when nothing was cut."
            ),
            "value": {
                "cik": "0001046179",
                "company_name": "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD",
                "filings": [
                    {
                        "form": "6-K",
                        "filing_date": "2026-12-10",
                        "accession_number": "0001046179-26-000120",
                        "url": "https://www.sec.gov/Archives/edgar/data/1046179/000104617926000120/a6k.htm",
                        "description": "6-K filed 2026-12-10",
                    }
                ],
                "error": None,
                "unavailable": False,
                "truncated_forms": {"6-K": "2026-09-15"},
            },
        },
    },
    # Since T-202 a filing whose LLM section extraction failed comes back with empty
    # sections plus extraction_error, and is not cached. Callers must not read the
    # empty sections as "this filing has no risk factors".
    "edgar_filing_content": {
        "extraction_failed": {
            "summary": "Section extraction failed for a filing",
            "description": (
                "When the LLM section extraction fails for a filing, that filing has empty "
                "`sections` and an `extraction_error` string. This is a temporary failure, "
                "not a filing with no content: retry later. The failed result is not cached."
            ),
            "value": {
                "filings": [
                    {
                        "form": "10-Q",
                        "filing_date": "2026-07-31",
                        "accession_number": "0000320193-26-000020",
                        "sections": {},
                        "extraction_error": "Section extraction failed; try again later",
                    }
                ],
                "error": None,
            },
        },
        # Since T-284 a filing whose document could not be fetched from sec.gov (429,
        # timeout, 5xx) stays in the answer with blank sections plus download_error,
        # instead of being dropped; read it the same way as extraction_error.
        "download_failed": {
            "summary": "A filing's document could not be downloaded",
            "description": (
                "When sec.gov does not hand over one filing's document (rate limit, timeout, "
                "server error) but other filings in the answer did load, that filing stays in "
                "the list with every section set to an empty string and a `download_error` "
                "string. With `raw=true` it has `text: \"\"` and `char_count: 0` instead. This "
                "is a temporary failure, not a filing with no content: retry later. It is not "
                "cached. If every filing fails to download the route answers 503 instead."
            ),
            "value": {
                "filings": [
                    {
                        "form": "10-K",
                        "filing_date": "2025-10-31",
                        "accession_number": "0000320193-25-000079",
                        "download_error": (
                            "Filing document could not be downloaded right now; try again later"
                        ),
                        "sections": {
                            "risk_factors": "",
                            "management_mda": "",
                            "competition": "",
                            "business_overview": "",
                            "legal_proceedings": "",
                            "market_risk_disclosures": "",
                        },
                    }
                ],
                "error": None,
            },
        },
    },
}


def data_responses(
    example_key: str,
    *,
    ticker_404: bool = True,
    auth: bool = False,
    extra: Optional[Dict[Union[int, str], Dict[str, Any]]] = None,
) -> Dict[Union[int, str], Dict[str, Any]]:
    """Documentation-only `responses` for a bare-dict data endpoint.

    Documentation-only on purpose: a `response_model` would filter the real response,
    so a model missing one vendor-specific key would silently drop it in production --
    see the module docstring. The 200 example is captured from a real call (see
    `scripts/capture_openapi_examples.py`), not hand-typed, for the same reason.

    Return type matches FastAPI's own `responses` param (`Dict[int | str, ...]`,
    fastapi/routing.py) rather than `Dict[int, ...]` -- dict is invariant in its key
    type, so the narrower annotation doesn't unify with the param type under strict
    type checking even though every key here happens to be an int.
    """
    from api_docs_examples import EXAMPLES  # generated file; see the capture script

    responses: Dict[Union[int, str], Dict[str, Any]] = {}
    example = EXAMPLES.get(example_key)
    extra_200 = EXTRA_200_EXAMPLES.get(example_key)
    if example is not None and extra_200:
        named = {"captured": {"summary": "Typical response", "value": example}}
        named.update(extra_200)
        responses[200] = {"content": {"application/json": {"examples": named}}}
    elif example is not None:
        responses[200] = {"content": {"application/json": {"example": example}}}
    if ticker_404:
        responses[404] = {"content": {"application/json": {"example": ERR_404_TICKER}}}
        # The same quote lookup that gives the 404 gives this when the provider is down;
        # fundamentals/statements/charts (T-211) and analyst recommendations/insider
        # transactions (T-264), price history (T-272, T-274) and the company profile /
        # extended info / similar tickers (T-275) and fund info / company officers (T-279)
        # also give it when their own Yahoo fetch fails.
        responses[503] = {"content": {"application/json": {"example": ERR_503_PROVIDER}}}
    elif example_key in _PROVIDER_503_NO_TICKER:
        example_503 = _NO_TICKER_503_EXAMPLES.get(example_key, ERR_503_PROVIDER)
        responses[503] = {"content": {"application/json": {"example": example_503}}}
    if auth:
        responses[401] = {"content": {"application/json": {"example": ERR_401}}}
    if extra:
        responses.update(extra)
    return responses


def _dependant_calls(dependant: Any) -> List[Callable]:
    """Flatten a route's dependency tree into the list of callables it reaches."""
    calls: List[Callable] = []
    if dependant.call is not None:
        calls.append(dependant.call)
    for sub in dependant.dependencies:
        calls.extend(_dependant_calls(sub))
    return calls


def _route_methods(route: APIRoute) -> Set[str]:
    return {m.lower() for m in route.methods if m not in ("HEAD", "OPTIONS")}


def _admin_gated_operations(app: FastAPI) -> Set[Tuple[str, str]]:
    """(path, method) pairs whose dependency tree reaches get_current_admin_user.

    Derived rather than listed by prefix, so a new admin route anywhere -- not
    just under /api/admin -- is redacted by construction. POST /api/sync/major-stocks
    and POST /api/tokens/top-up are exactly the routes this catches despite living
    outside /api/admin.
    """
    ops: Set[Tuple[str, str]] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if get_current_admin_user in _dependant_calls(route.dependant):
            ops.update((route.path, m) for m in _route_methods(route))
    return ops


def _optional_auth_operations(app: FastAPI) -> Set[Tuple[str, str]]:
    """(path, method) pairs that accept but don't require auth.

    get_current_user (auth.py) calls get_current_user_optional directly rather than
    through Depends, so it never shows up as a node in its own dependants' trees --
    that's what keeps this predicate clean: a route depending on get_current_user
    never also matches "optional_in and required_not_in".
    """
    ops: Set[Tuple[str, str]] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        calls = _dependant_calls(route.dependant)
        if get_current_user_optional in calls and get_current_user not in calls:
            ops.update((route.path, m) for m in _route_methods(route))
    return ops


def _collect_schema_refs(node: Any, refs: Set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            refs.add(ref.rsplit("/", 1)[-1])
        for value in node.values():
            _collect_schema_refs(value, refs)
    elif isinstance(node, list):
        for item in node:
            _collect_schema_refs(item, refs)


def _prune_orphan_schemas(schema: Dict[str, Any]) -> None:
    """Drop components.schemas entries no surviving path can reach.

    Path-level redaction alone leaves orphaned schemas that describe the redacted
    endpoints' request/response shapes (e.g. AdminAddTokensBody, TopUpRequest) --
    those still leak through components even once no path references them directly
    by name, so this walks $ref reachability transitively, including schema-to-schema
    refs (a surviving schema whose property refs another schema keeps it alive too).
    """
    schemas = schema.get("components", {}).get("schemas")
    if not schemas:
        return
    frontier: Set[str] = set()
    _collect_schema_refs(schema.get("paths", {}), frontier)
    reachable: Set[str] = set()
    while frontier:
        name = frontier.pop()
        if name in reachable:
            continue
        reachable.add(name)
        body = schemas.get(name)
        if body is not None:
            _collect_schema_refs(body, frontier)
    for name in list(schemas.keys()):
        if name not in reachable:
            del schemas[name]


def build_public_openapi(app: FastAPI) -> Dict[str, Any]:
    """Redacted OpenAPI schema: no admin/payment ops, no orphaned components.

    Mirrors FastAPI's own app.openapi() (fastapi/applications.py) call to get_openapi
    so nothing it would normally include gets silently dropped, then redacts.
    """
    if app.openapi_schema:
        return app.openapi_schema

    schema = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        summary=app.summary,
        description=app.description,
        terms_of_service=app.terms_of_service,
        contact=app.contact,
        license_info=app.license_info,
        routes=app.routes,
        webhooks=app.webhooks.routes,
        tags=app.openapi_tags,
        servers=app.servers,
        separate_input_output_schemas=app.separate_input_output_schemas,
    )

    admin_ops = _admin_gated_operations(app)
    optional_ops = _optional_auth_operations(app)
    paths = schema.get("paths", {})

    for prefix in REDACTED_PATH_PREFIXES:
        for path in list(paths.keys()):
            if path.startswith(prefix):
                del paths[path]

    for path in list(paths.keys()):
        operations = paths[path]
        for method in list(operations.keys()):
            if method == "parameters":
                continue
            if (path, method) in admin_ops:
                del operations[method]
        if not any(k != "parameters" for k in operations.keys()):
            del paths[path]

    for path, method in optional_ops:
        op = paths.get(path, {}).get(method)
        if op and "security" in op:
            op["security"] = [{"HTTPBearer": []}, {}]

    _prune_orphan_schemas(schema)

    app.openapi_schema = schema
    return schema


def install_public_openapi(app: FastAPI) -> None:
    """Override app.openapi with the redacted builder above.

    FastAPI calls self.openapi() per request to the schema route (applications.py),
    so overriding the bound method -- the same pattern FastAPI's own docs show for
    customizing the schema -- applies the redaction there without touching routing.
    """
    app.openapi_schema = None

    def _openapi() -> Dict[str, Any]:
        return build_public_openapi(app)

    app.openapi = _openapi
