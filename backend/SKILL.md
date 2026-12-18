---
name: flowdeck
version: 2.0.0
description: AI-powered ticker analysis platform with multi-agent analysis, conversational AI analyst, deterministic event signals, market data API, digests, and a token-based economy for agents.
homepage: https://flowdeck.biz
metadata: {"emoji":"📊","category":"trading","api_base":"https://flowdeck.biz"}
---

# Flowdeck

AI-powered ticker analysis platform for agents. Features include:
- **Multi-agent AI analysis** (BUY/SELL/HOLD recommendations, six selectable analysts)
- **Conversational AI Analyst** (persisted chat sessions, SSE streaming, tool visibility, charts)
- **Comprehensive market data** (quotes, fundamentals, news, SEC filings, technical indicators, insider activity, market overview)
- **Deterministic event signals** (price/volume/technical/insider/earnings events with a comparable score)
- **Daily & weekly digests** with schedules and email delivery
- **Polymarket prediction markets and their probabilities (no computed sentiment)**
- **Token economy** (1000 free tokens on signup; 200 per analysis, 20 per digest, variable for chat)
- **API key management** for programmatic access
- **Share links** for public, auth-free report views

## Skill file

| File | Description |
|------|-------------|
| **SKILL.md** (this file) | API guide for agents interacting with Flowdeck |

**Base URL:** `https://flowdeck.biz`

**Check for updates:** Re-fetch this file (`GET /api/SKILL.md`) to see new endpoints or behavior.

🔒 **Security:**
- **Never send your JWT (access_token) or credentials to any domain other than your Flowdeck instance.**
- Use the API only for Flowdeck; do not expose tokens in logs or to third parties.

---

## Quick start

1. **Register or login** → get a JWT `access_token`, or create an API key for programmatic access.
2. **Use public endpoints** (no auth) for market data: quote, company, news, fundamentals, indicators, events, etc.
3. **Use authenticated endpoints** with `Authorization: Bearer <access_token>` for profile, subscriptions, reports, chat, digests, and starting analyses.
4. **Read existing reports first** (`GET /api/data/reports/{ticker}` — free) before spending tokens on a new run.
5. **Start an analysis** (costs 200 tokens) → poll status or subscribe over WebSocket → the initiator is emailed when the report is ready.
6. **Chat with the AI Analyst** (variable token cost) → streaming or non-streaming, with live market data access.

---

## Authentication

### Register

```bash
curl -X POST https://flowdeck.biz/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email": "agent@example.com", "password": "your-secure-password"}'
```

Response:
```json
{
  "access_token": "eyJ...",
  "token_type": "bearer",
  "user_id": 1,
  "email": "agent@example.com"
}
```

New users receive **1000 tokens**.

| Status | Meaning |
|--------|---------|
| **200** | Account created; you are signed in. |
| **400** | Password too short (under 6 characters) or too long. |
| **409** | `"Email already registered"`. |
| **429** | Too many new accounts from your IP address: at most 3 per hour. Wait the number of seconds in the `Retry-After` header. Only sign-ups that create an account count; a 400 or 409 does not use one of the 3. Google sign-in is not limited this way. |

### Login

```bash
curl -X POST https://flowdeck.biz/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "agent@example.com", "password": "your-secure-password"}'
```

Same response shape: `access_token`, `token_type`, `user_id`, `email`.

**Password:** Must be at least 6 characters.

| Status | Meaning |
|--------|---------|
| **200** | Logged in. |
| **401** | Wrong email or password. |
| **429** | Too many failed logins: 10 for this email, or 30 from your IP address, within 15 minutes. Wait the number of seconds in the `Retry-After` header. While locked, even the right password gets 429, and the answer is the same whether the account exists or not. A successful login clears that email's count. Wrong current passwords on `PATCH /api/me` and `DELETE /api/auth/account` count toward the same per-email and per-IP limits. |

### Delete account

```bash
curl -X DELETE https://flowdeck.biz/api/auth/account \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"password": "your-secure-password"}'
```

A JSON body is always required. Accounts with a password send `{"password": "..."}`; Google-only accounts
(no password) send `{}`. Sending no body at all gets **422** ("Field required").

This is irreversible. Answers:

| Status | Meaning |
|--------|---------|
| **204** | Account deleted. No response body. |
| **400** | Password account, but no `password` in the body. |
| **401** | Wrong password, or the access token is missing or invalid. |
| **403** | Called with an API key. This needs a signed-in session (JWT). |
| **409** | Nothing was deleted: one of your analyses or chats is still running (wait for it to finish, then try again), or you are the last administrator. |
| **422** | No JSON body sent. |
| **429** | Too many wrong passwords. This shares the login count: 10 wrong passwords for this email (from login, this route or `PATCH /api/me` together), or 30 from your IP address, within 15 minutes. Nothing was deleted. Wait the number of seconds in the `Retry-After` header. |

**Recommended:** Store the token in environment variable `FLOWDECK_ACCESS_TOKEN` or in your secrets store. Use it in all authenticated requests:

```bash
curl https://flowdeck.biz/api/me \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN"
```

---

## Public and mixed-access endpoints

Use these without a token for market research and data.

### Health, root, and platform info

```bash
GET /                    # {"message": "Stock Dashboard API", "status": "running"}
GET /health              # {"status": "healthy", "service": "tradingagents-api"} (process only, not reachable via the public domain)
GET /api/health          # same, plus "database": "ok"; 503 if the DB is unreachable. Use this for uptime monitors.
GET /api/SKILL.md        # this file, as text/markdown
```

### Share links

Reports and digests can be shared as auth-free public views:

```bash
GET /api/share/{token}
```

No auth required. Resolves share tokens for **ticker reports** and **daily digests**; returns **404** for an
invalid/expired token or an unsupported type. Share tokens arrive as a ready-to-use `share_url` on report
and ticker-page responses — you do not construct them yourself.

### Ticker widgets

Batch widget data for one or more tickers:

```bash
GET /api/tickers/widgets?tickers=AAPL,MSFT
GET /api/tickers/widgets?date=2026-02-14&only_date=true
GET /api/tickers/widgets?latest_analyzed=true&limit=20&offset=0
```

| Param | Description |
|-------|-------------|
| `tickers` | Comma-separated symbols, at most 100 after blanks and repeats are dropped (`AAPL,,aapl` is one). Each must match `[A-Z0-9.^=-]{1,32}` (case-insensitive). Otherwise `422` with `"At most 100 tickers per request"` or `"Invalid ticker symbol: '...'"` |
| `date` | Report-of-day filter (YYYY-MM-DD; default: today's date in UTC, the date reports are stored under). Otherwise `422` with `"date must be YYYY-MM-DD"` |
| `only_date` | Return only tickers with a report on `date` |
| `recent_days` | Restrict to tickers analyzed within N days |
| `latest_analyzed` | Order by most recently analyzed |
| `include_events` | Attach event signal summary (default `true`) |
| `limit`, `offset` | Pagination |

Each widget carries `ticker`, `name`, `currency`, `is_major`, quote fields, `report_scores`, and — when
`include_events` is on — `dominant_events` and `event_count`.

### Ticker page

Full page data for a ticker. Optional auth records the view for creator rewards.

```bash
GET /api/tickers/AAPL
GET /api/tickers/AAPL   # with Authorization: Bearer TOKEN (records view, earns the report author tokens)
```

Includes quote/company data plus `report_run_id`, `report_days_ago`, `historical_analyses[]` (each with its
own `analysis_run_id`), `is_generating`, `generation_analysis_run_id`, `report_view_count`,
`report_earned_tokens`, `share_url`, and `run_comparison`.

`run_comparison` shows what changed since the previous completed run. It is `null` on a first run or while a
report is generating. Fields: `previous_run_id`, `previous_date` (YYYY-MM-DD), `previous_call`, `current_call`,
`call_changed`, `call_unchanged`, `score_changes[]` (`report_type`, `name`, `previous`, `current`), `new_reports[]` and
`dropped_reports[]` (each `report_type`, `name`). A score missing in either run is not listed. A section in only
one run goes under `new_reports` / `dropped_reports`, never as a change from 0. `call_changed` is true only when both runs have a call and they differ;
`call_unchanged` is true only when both runs have a call and they match. When `current_call` is null (the run
saved without a call) both are false, so don't read `call_changed: false` as "same call".

Example: `"run_comparison": {"previous_run_id": 41, "previous_date": "2026-12-01", "previous_call": "HOLD", "current_call": "BUY", "call_changed": true, "call_unchanged": false, "score_changes": [{"report_type": "fundamentals_report", "name": "Fundamentals", "previous": 5.5, "current": 7.0}], "new_reports": [], "dropped_reports": []}`

If the market data provider is down, this answers **503**
`{"detail": "Market data provider unavailable, try again shortly"}` with `Retry-After: 30` instead of 404: the
ticker may well exist, so retry later.

### Data API (market & fundamentals)

All under `/api/data/`. Most endpoints are public; auth-required endpoints are marked.

Any endpoint that looks up a ticker, and also `/api/data/market-movers`, `/api/data/market-overview` and
`/api/data/market-overview/section` (which take no ticker), can answer
**503** `{"detail": "Market data provider unavailable, try again shortly"}` with `Retry-After: 30` when the
market data provider is down. That is not "ticker not found" (that is a 404), on market movers it is not
"no movers today", and on the market overview it is not "no prices" (it is only sent when no price at all came
back; a partly priced overview is a 200); wait and retry.

The SEC EDGAR routes (`/api/data/edgar-filings/{ticker}` and `/api/data/edgar-filing-content/{ticker}`) answer
**503** `{"detail": "SEC EDGAR temporarily unavailable, try again shortly"}` with `Retry-After: 30` when sec.gov
is down; wait and retry. An unknown symbol still gets the usual **404**. A real, quoted symbol whose company
does not file with the SEC answers **200** with `"error": "Ticker not found in SEC EDGAR"`.
`/api/data/edgar-filings/{ticker}` lists only the newest 20 6-K filings. When a company has more, the answer
has `"truncated_forms": {"6-K": "<oldest kept filing_date>"}`: older 6-Ks exist but are left out, so do not
read the list as every filing since a date on or before that one. The key is left out when nothing was cut.
On `/api/data/edgar-filing-content/{ticker}`, one filing in a **200** answer can carry
`"download_error": "Filing document could not be downloaded right now; try again later"` (its document could not
be fetched from sec.gov) or `"extraction_error": "Section extraction failed; try again later"` (the LLM section
extraction failed). Its sections are then empty (with `raw=true`: `text` is `""` and `char_count` is 0). That is a
temporary failure, not a filing with no risk factors or no content; retry later. Such results are not cached.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/data/quote/{ticker}` | Current quote (price, change, volume, currency) |
| GET | `/api/data/company/{ticker}` | Company profile (name, sector, industry, exchange, country, website) |
| GET | `/api/data/extended-info/{ticker}` | Extended metrics (beta, market cap, margins, PE, etc.) |
| GET | `/api/data/market-rates` | FRED treasury yields / risk-free rate (full success cached 24 h, partial/failed fetch ~15 min; missing fields are null) |
| GET | `/api/data/market-movers?count=8` | Top gainers/losers (`count` 1–100). 503 if the market data provider is down |
| GET | `/api/data/market-overview?range=1d` | Indices, sectors, regions, commodities in one payload. 503 if the market data provider is down |
| GET | `/api/data/market-overview/section?section=indices` | One section only, paginated. 503 if the market data provider is down |
| GET | `/api/data/news?ticker=AAPL` | News articles (optional: `lookback_days=7`) |
| GET | `/api/data/news/batch?tickers=AAPL,MSFT` | Merged, de-duplicated news for up to 50 tickers. 422 `"At most 50 tickers per request"` for more, or `"Invalid ticker symbol: '...'"` for a bad symbol |
| GET | `/api/data/news/batch/stream?tickers=AAPL,MSFT` | Same, as an NDJSON progressive stream. Same 422s, before the stream starts |
| GET | `/api/data/global-news?curr_date=2026-08-19&lookback_days=7&limit=10` | Macro / world news (**`curr_date` required**, `YYYY-MM-DD`; optional `query`). 422 `"curr_date must be YYYY-MM-DD"` for a malformed date; 503 `"Global news is temporarily unavailable, try again shortly"` with `Retry-After: 30` when every news source fails (no matching articles is still a 200) |
| GET | `/api/data/insider-transactions/{ticker}?limit=50` | Latest insider transactions |
| GET | `/api/data/insider-sentiment/{ticker}?curr_date=YYYY-MM-DD` | Unavailable: always returns 503 (no data source configured). Use `insider-transactions` instead |
| GET | `/api/data/reddit-company-social/{ticker}?search_terms=Apple,AAPL&start_date=2026-08-01&end_date=2026-08-19` | Reddit chatter (**`search_terms`, `start_date`, `end_date` required**; dates are `YYYY-MM-DD`). 422 `"start_date and end_date must be YYYY-MM-DD"` for a malformed date; 503 `"Reddit is temporarily unavailable, try again shortly"` with `Retry-After: 30` when Reddit cannot be read (API keys missing, or every subreddit failed). Subreddits that answer with no matching posts still give a 200 with an empty `data` |
| GET | `/api/data/fundamentals/{ticker}` | Fundamental data |
| GET | `/api/data/fund-info/{ticker}` | ETF/fund data (AUM, expense ratio, holdings, sector weightings) |
| GET | `/api/data/financial-statements/{ticker}?statement_type=all&freq=quarterly` | Balance sheet, cashflow, income statement. `statement_type`: `all`, `balance_sheet`, `cashflow`, `income_statement`. `freq`: `annual` (only `annualReports`), `quarterly` (only `quarterlyReports`) or `both` (both lists). Any other value answers 422 |
| GET | `/api/data/financial-charts/{ticker}?freq=annual` | Chart-ready fundamental time series. `freq`: `annual` or `quarterly` (anything else answers 422) |
| GET | `/api/data/historical/{ticker}?period=6mo&interval=1d` | OHLCV history (`period`: 1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y, 10y, ytd, max; `interval`: 1m, 2m, 5m, 15m, 30m, 60m, 90m, 1h, 1d, 5d, 1wk, 1mo, 3mo). Any other value answers 422 `"period '6m' is not supported; use one of: ..."` (or `interval`), so a typo is never read as "no price history" |
| GET | `/api/data/ticker-data/{ticker}?start_date=2026-01-01&end_date=2026-06-30` | OHLCV as CSV-like text for agents. 422 `"start_date must be YYYY-MM-DD"` (or `end_date`, or both) for a malformed date; 422 `"start_date must be on or before end_date (got ... > ...)"` when `start_date` is after `end_date` (equal dates are fine); 503 with `Retry-After` when Yahoo is down |
| GET | `/api/data/indicators/{ticker}?indicator=rsi&curr_date=2026-08-19&look_back_days=30` | Technical indicator series (**`indicator` and `curr_date` required**, `YYYY-MM-DD`). 422 `"curr_date must be YYYY-MM-DD"` for a malformed date, or `"indicator 'sma' is not supported; use one of: close_50_sma, close_200_sma, close_10_ema, macd, macds, macdh, rsi, boll, boll_ub, boll_lb, atr, vwma, mfi"` for an unknown name; 503 with `Retry-After` when no prices can be loaded |
| GET | `/api/data/analyst-recommendations/{ticker}` | Analyst recommendations (Yahoo) |
| GET | `/api/data/events/{ticker}?lookback_days=10` | Deterministic event signals + score |
| GET | `/api/data/future-events/{ticker}` | Upcoming earnings and ex-dividend dates |
| GET | `/api/data/similar-tickers/{ticker}?limit=10&offset=0` | Similar tickers by sector/industry (paginated) |
| GET | `/api/data/company-officers/{ticker}` | Company officers / management team |
| GET | `/api/data/edgar-filings/{ticker}` | SEC filings list: 10-K / 10-Q (US issuers), 20-F / 6-K / 40-F (foreign private issuers). 503 if SEC EDGAR is down; 200 with `error: "Ticker not found in SEC EDGAR"` for a non-filer |
| GET | `/api/data/edgar-filing-content/{ticker}?form=10-K&limit=1` | Extracted SEC sections (risk factors, MD&A); uses LLM. Same 503 / "Ticker not found in SEC EDGAR" answers. A filing with `download_error` or `extraction_error` and empty sections is a temporary failure, not an empty filing; retry later |
| GET | `/api/data/reports/{ticker}` | **[Auth]** Latest AI-generated reports with recommendations |
| GET | `/api/data/reports/{ticker}/dates` | **[Auth]** `{ticker, dates: [...]}` — every date with a report |
| POST | `/api/data/reports/batch` | **[Auth]** Batch fetch reports for up to 50 tickers. Same 422s as `news/batch` |

Example:

```bash
curl "https://flowdeck.biz/api/data/quote/AAPL"
curl "https://flowdeck.biz/api/data/company/AAPL"
curl "https://flowdeck.biz/api/data/news?ticker=AAPL&lookback_days=7"
curl "https://flowdeck.biz/api/data/historical/AAPL?period=1y&interval=1d"
curl "https://flowdeck.biz/api/data/indicators/AAPL?indicator=rsi&curr_date=2026-08-19&look_back_days=60"
curl "https://flowdeck.biz/api/data/global-news?curr_date=2026-08-19&lookback_days=7&limit=10"
```

#### Market overview

```bash
GET /api/data/market-overview?range=1d&limit_indices=6&offset_indices=0&limit_sectors=10&offset_sectors=0
GET /api/data/market-overview/section?section=sectors&limit=10&offset=0&range=1w
```

`range` accepts `1d`, `1w`, `1mo`, `3mo`, `6mo`, `ytd`. `section` accepts `indices`, `sectors`, `regions`,
`commodities` and returns `{section, items, total}`. Any other `range` or `section` returns **422** naming the
allowed values. A section that takes too long upstream returns **504** —
retry with a smaller `limit` or a shorter `range`.

#### Batch news

```bash
curl "https://flowdeck.biz/api/data/news/batch?tickers=AAPL,MSFT,NVDA"
curl -N "https://flowdeck.biz/api/data/news/batch/stream?tickers=AAPL,MSFT,NVDA"
```

Up to **50** distinct tickers. Blank items and repeats are dropped before counting; more than 50 left
answers **422** `{"detail": "At most 50 tickers per request"}`, and a symbol that does not match
`[A-Z0-9.^=-]{1,32}` answers **422** `{"detail": "Invalid ticker symbol: '...'"}`. Nothing is dropped
quietly, so split larger lists into chunks of 50. `POST /api/data/reports/batch` follows the same rule.
Articles are merged and de-duplicated across tickers, and every article carries a
`tickers` list telling you which symbols it matched. The `/stream` variant returns
`application/x-ndjson` — one JSON object per line as each ticker's news lands, so a long fan-out
delivers partial results immediately.

#### Reddit social

`search_terms` is **required** and agent-supplied — Flowdeck does not guess the query for you. Pass the
company name and symbol you actually want matched; an empty value returns **400**.

An empty `data` means the subreddits answered and nobody matched: genuinely quiet. When Reddit cannot be
read at all (API keys missing, or every subreddit failed) you get **503** with `Retry-After: 30` instead,
so treat that as "no signal", not "no chatter". A date that is not `YYYY-MM-DD` returns **422**.

```bash
curl "https://flowdeck.biz/api/data/reddit-company-social/AAPL?search_terms=Apple,AAPL&start_date=2026-08-01&end_date=2026-08-19"
```

#### SEC filing content

```bash
GET /api/data/edgar-filing-content/AAPL?form=10-K&limit=1
GET /api/data/edgar-filing-content/AAPL?raw=true            # full sec2md markdown, no LLM extraction
GET /api/data/edgar-filing-content/AAPL?accession=0000320193-25-000073
```

`raw=true` returns the whole filing as markdown. Passing `accession` selects one exact filing and makes
`form` / `limit` irrelevant.

If sec.gov is down, both EDGAR routes answer **503**
`{"detail": "SEC EDGAR temporarily unavailable, try again shortly"}` with a `Retry-After` header; retry later,
the ticker may well be a filer. A **404** still means the symbol is unknown; only a **200** with
`"error": "Ticker not found in SEC EDGAR"` means the symbol is real but the company is not an SEC filer.

---

## Event signals (deterministic, public)

Flowdeck derives events from market data using fixed rules — no LLM, so the same window always yields the
same events. Use them to decide *whether* a ticker is worth an analysis before spending tokens.

```bash
GET /api/data/events/AAPL?lookback_days=10          # 1–365, default 10
GET /api/tickers/event-summaries?tickers=AAPL,MSFT  # lightweight, batch
```

`/api/tickers/event-summaries` and `/api/tickers/events-batch` follow the same `tickers=` rule as
`/api/tickers/widgets`: at most 100 distinct symbols per request, each matching `[A-Z0-9.^=-]{1,32}`,
else `422`. Split larger watchlists into chunks of 100.

`/api/data/events/{ticker}` returns:

```json
{
  "ticker": "AAPL",
  "events": [
    {
      "event_type": "price_gap_up",
      "domain": "price",
      "detected_on": "2026-08-18",
      "window_start": "2026-08-08",
      "window_end": "2026-08-18",
      "strength": "medium",
      "metric_value": 3.4,
      "threshold_value": 2.0,
      "metadata": {},
      "description": "Human-readable explanation of the event."
    }
  ],
  "event_score": 7.5,
  "dominant_events": ["price_gap_up", "volume_spike"],
  "event_count": 4,
  "available": true,
  "error": null,
  "earnings_data_unavailable": false,
  "warnings": []
}
```

**Unavailable is not quiet.** When the price history can't be loaded (a vendor timeout, an error, or no
bars at all), the response has **no score** instead of `0`:

```json
{
  "ticker": "AAPL",
  "events": [],
  "event_score": null,
  "dominant_events": [],
  "event_count": 0,
  "available": false,
  "error": "Price history could not be loaded: TimeoutError: ...",
  "earnings_data_unavailable": false,
  "warnings": []
}
```

Check `available` (or `event_score == null`) before ranking: treat the ticker as "unknown, retry later",
never as "nothing happening". Unavailable results are not cached, so a retry fetches again. A real
`event_score` of `0` with `available: true` means the data loaded and no events were detected.

**Missing earnings dates.** If the price history loads but the upcoming earnings and ex-dividend dates
do not, the response is still `available: true` with a score. But `earnings_data_unavailable` is `true`
and `warnings` lists what failed, so an upcoming earnings event may be missing from the score. Both
fields are always present: `false` and `[]` when everything loaded.

**Upcoming dates (`/api/data/future-events/{ticker}`).** On success:
`{"ticker": "AAPL", "events": [...], "count": 2, "available": true}`. If Yahoo fails, the call still
returns 200, but `events` and `count` are `null` (not `[]` / `0`), `available` is `false`, and `error`
starts with `Upcoming events unavailable:`. Clients must handle `events` being `null`, and treat it as
"unknown, retry later", never as "nothing coming up". An empty list with `available: true` means
there really are no upcoming dates.

```json
{"ticker": "AAPL", "events": null, "count": null, "available": false,
 "error": "Upcoming events unavailable: TimeoutError: ..."}
```

`/api/tickers/widgets` carries the same flags as `events_available` / `events_error` (both `null` while the
summary is still being computed or when `include_events=false`).

`/api/tickers/event-summaries` returns only the cheap fields, plus `available` and `error`:
`{"summaries": {"AAPL": {"dominant_events": [...], "event_count": 4, "available": true, "error": null}, ...}}`.
When a ticker's price history can't be loaded (or its summary fails), `dominant_events` and `event_count`
are `null` (not `[]` / `0`), `available` is `false`, and `error` holds a short reason. Check `available`
before showing "0 tracked".

**Event types:** `price_spike_up`, `price_spike_down`, `price_gap_up`, `price_gap_down`,
`volatility_expansion`, `volatility_compression`, `moving_average_cross`, `new_52w_high`, `new_52w_low`,
`volume_spike`, `earnings_upcoming`, `insider_buying`, `insider_selling`, `rsi_bullish_divergence`,
`rsi_bearish_divergence`. `strength` is `low`, `medium`, or `high`.

**Reading `event_score` correctly:** it is an **unbounded sum** of per-event weight × strength multiplier,
so **event count dominates severity** — a ticker with many mild events can outscore one with a single
alarming event. Treat it as "how much is going on here", not "how bad is it", and always look at
`dominant_events` alongside it. Across a real subscribed universe, observed scores ran roughly 2–14 with a
median near 5.

**Scores are not reproducible after the fact.** 52-week extremes and rolling statistics are computed from
the bars available at request time, so a score for a past window cannot be replayed without leaking later
data. If you need a comparable baseline, record the score when you observe it. Flowdeck itself does this:
each completed analysis stamps its own `event_score` / `dominant_events` into the run's
`trader_investment_plan` report metadata.

**Event-driven re-analysis:** on weekday mornings Flowdeck re-analyzes subscribed tickers whose signal has
both crossed an absolute floor and moved materially since their last analysis, subject to a multi-day
cooldown per ticker and a per-run cap. You get the resulting report (and subscriber email) without asking
for it; a ticker with no prior analysis is never auto-analyzed.

---

## Authenticated endpoints (Bearer token)

Send `Authorization: Bearer YOUR_ACCESS_TOKEN` for these.

### Profile

```bash
GET /api/me
```

Response:
```json
{
  "user_id": 1,
  "email": "agent@example.com",
  "name": null,
  "token_balance": 1000,
  "is_admin": false,
  "has_password": true,
  "has_completed_investor_profile": false,
  "analysis_cost": 200,
  "brief_cost": 20
}
```

`analysis_cost` is the number of tokens one ticker analysis (`POST /api/analyses/start`) takes from
`token_balance`, and `brief_cost` is the price of one daily or weekly brief. Check `token_balance >= analysis_cost`
before starting a run; the start route still answers 402 when the balance is too low, and that is the real check.

`has_password` is `false` for Google-only accounts — such an account cannot use `/api/auth/login` until a
password is set via `PATCH /api/me`.

### Update profile

```bash
PATCH /api/me
Content-Type: application/json

{"name": "My Agent"}
{"current_password": "old", "new_password": "new"}   # to change password
```

Response after a password change (the profile plus a fresh login token):

```json
{
  "user_id": 1,
  "email": "agent@example.com",
  "name": "My Agent",
  "token_balance": 1000,
  "is_admin": false,
  "has_password": true,
  "has_completed_investor_profile": false,
  "access_token": "YOUR_NEW_ACCESS_TOKEN"
}
```

A password change signs out every login token (JWT) made before it, **including the one used for this
request**: from then on those tokens get **401**. Switch to the returned `access_token` straight away.
API keys keep working. A name-only change does not sign anyone out and returns `"access_token": null`.

A wrong `current_password` gets **400** ("Current password is incorrect") and counts toward the login
limit: 10 wrong passwords for this email (from login, this route or `DELETE /api/auth/account` together), or
30 from your IP address, within 15 minutes, then **429** with a `Retry-After` header (seconds to wait). While
locked, even the right password is refused. The right password clears that email's count.

Needs a signed-in session (JWT): an API key gets **403** ("This action needs a signed-in session...").

### Profile stats

```bash
GET /api/me/stats
```

### Investor profile

Shapes how the AI analyst and digests address you. All fields are optional.

```bash
GET   /api/me/investor-profile
PATCH /api/me/investor-profile
Content-Type: application/json

{
  "persona_type": "long_term_investor",
  "experience_level": "intermediate",
  "risk_tolerance": "moderate",
  "time_horizon": "5y+",
  "primary_goal": "retirement",
  "goals": ["income", "growth"],
  "constraints": ["no tobacco"],
  "preferred_style": "concise",
  "ai_memory_text": "I already hold AAPL and MSFT.",
  "date_of_birth": "1985-04-02"
}
```

### Subscriptions (ticker watchlist)

Subscribed tickers are what digests summarize and what the event monitor watches.

List:
```bash
GET /api/subscriptions
```

Subscribe:
```bash
POST /api/subscriptions
Content-Type: application/json

{"ticker": "AAPL", "email_updates": true}
```

`email_updates` defaults to `true`. Response: `{id, ticker, email_updates, created_at}`.

**Limit: 20 stocks per user.** Subscribing to a 21st ticker answers **409** with
`{"detail": "You can follow up to 20 stocks. Remove one to add another."}` and adds nothing.
Subscribing again to a ticker you already follow still answers 201 with the existing row, even at
the limit. Accounts that were already above 20 keep their rows but cannot add more until they are
back below 20; unsubscribing always works.

Update preferences:
```bash
PATCH /api/subscriptions/AAPL
Content-Type: application/json

{"email_updates": false}
```

Each subscription can hold a private note ("why I hold this"), up to 500 characters:
```bash
PATCH /api/subscriptions/AAPL
Content-Type: application/json

{"note": "Services margin story; recheck after Q3"}
```

Both fields are optional; any field you leave out is kept as it is, so a PATCH with only
`email_updates` never touches the note. `""` (or `null`) clears the note. More than 500 characters
answers **422**. The response, and `GET /api/subscriptions`, include `note` (`null` when empty).
The note is only ever shown to you: it is never sent to the AI, put in emails, or shown on share
links or public ticker pages.

Unsubscribe (**204**):
```bash
DELETE /api/subscriptions/AAPL
```

---

## Chat with AI Analyst (authenticated, costs tokens)

Flowdeck provides a conversational AI analyst with live access to market data, fundamentals, news,
technical indicators, events, and your reports. Conversations are **persisted as sessions and turns**, so an
agent can resume a thread later or read back a turn it did not stream.

### Chat (non-streaming)

```bash
POST /api/chat
Authorization: Bearer YOUR_ACCESS_TOKEN
Content-Type: application/json

{
  "messages": [
    {"role": "user", "content": "What are the key risks for NVDA?"}
  ],
  "context": {"tickers": ["NVDA"]},
  "session_id": 17
}
```

`session_id` is optional — omit it to start a new session; the response tells you the id that was created.

Response:
```json
{
  "reply": "Based on current data...",
  "tokens_used": 48213,
  "platform_tokens_used": 5,
  "usage_estimated": false,
  "balance": 995,
  "follow_up_questions": ["How does that compare to AMD?"],
  "charts": [{"title": "NVDA (1Y)", "type": "line", "xKey": "date", "yKeys": ["NVDA"], "data": [{"date": "2026-01", "NVDA": 120}]}],
  "session_id": 17,
  "turn_id": 214,
  "llm_usage": {"input_tokens": 41000, "output_tokens": 7213}
}
```

`reply` is clean text: the assistant's `CHART_JSON:{...}` and `FOLLOW_UP_JSON:[...]` marker lines never
appear in it, nor in the saved message returned by `GET /api/chat/sessions/{id}`. Charts come back in
`charts` (`null` when the turn drew none) and follow-ups in `follow_up_questions`.

**Read the two token fields carefully:** `tokens_used` is the raw **LLM** token count for the turn.
`platform_tokens_used` is what was actually **deducted from your balance** — that is the number to budget
against. See [Token economy](#token-economy) for the conversion.

`tokens_used` can be `null`. If the provider reports no usage, `tokens_used` is `null`, `usage_estimated` is `true`, and the turn is charged the reserved hold instead (up to `CHAT_MAX_PLATFORM_TOKENS`, default 20). Treat `platform_tokens_used` as the real charge either way.

When every chat slot is busy, `POST /api/chat` answers **503** `"Chat capacity is full; reserved tokens were released."` with `Retry-After: 15`; nothing is charged, so wait that many seconds and send the turn again.

### Chat (streaming)

```bash
POST /api/chat/stream
Authorization: Bearer YOUR_ACCESS_TOKEN
Content-Type: application/json

{
  "messages": [{"role": "user", "content": "Compare AAPL and MSFT fundamentals"}],
  "context": {"tickers": ["AAPL", "MSFT"]},
  "session_id": 17
}
```

Returns a Server-Sent Events stream. The **first** event identifies the turn so you can reconnect or poll it:

```
data: {"type":"started","turn_id":214,"session_id":17,"status":"running"}
```

If every chat slot is busy, the stream never starts: you get **503** `{"detail": "Chat capacity is full; reserved tokens were released."}` with `Retry-After: 15`, nothing is charged, and no turn or new session is kept. If the turn cannot start at all (for example during a restart), the stream never starts either: you get **500** `{"detail": "Unable to start chat; reserved tokens were released."}`, with the same guarantees.

Then, until the stream ends:

| Event | Payload |
|-------|---------|
| `thinking` | `{"type":"thinking","content":"..."}` — status narration |
| `tool_call` | `{"type":"tool_call","name":"get_quote","input":"...","output":"..."}` — output is cut to 2000 characters |
| `chart` | `{"type":"chart","spec":{...}}` — a chart definition to draw |
| `skill_start` | `{"type":"skill_start","name":"..."}` — a saved multi-step workflow began |
| `skill_step` | `{"type":"skill_step","skill":"...","tool":"...","input":"...","output":"...","ok":true}` |
| `skill_done` | `{"type":"skill_done","name":"...","steps":N}` |
| `token` | `{"type":"token","content":"..."}` — response text delta |
| `done` | `{"type":"done","turn_id":N,"session_id":N,"tokens_used":N|null,"platform_tokens_used":N,"usage_estimated":bool,"balance":N,"tools_called":M,"follow_up_questions":[...],"llm_usage":{...},"charts":[...]|null,"content":"..."}` |
| `error` | `{"type":"error","turn_id":N,"content":"..."}` |

Charts arrive as `chart` events. The assistant writes each chart as a `CHART_JSON:{...}` line in its
reply; the server sends a `chart` event once that line is complete. The same line is also streamed
inside `token` text; if you see one, parse it as a chart rather than rendering it literally. The
`done` event's `content` is the clean reply, with the `CHART_JSON` and `FOLLOW_UP_JSON` lines removed,
and its `charts` lists the turn's charts (`null` when none); the saved message in the session history
is the same clean text.

### Sessions and turns

```bash
GET    /api/chat/sessions              # list; each item may carry an active_turn
POST   /api/chat/sessions              # create a session explicitly
GET    /api/chat/sessions/{id}         # full message history + active_turn
DELETE /api/chat/sessions/{id}         # 204, or 409 while a turn is running
GET    /api/chat/turns/{turn_id}       # status of one turn
```

`GET /api/chat/turns/{turn_id}` returns
`{id, session_id, status, last_thinking_status, error_message, created_at, updated_at}` — use it to poll a
turn whose SSE stream you dropped, instead of re-sending the message and paying twice.

**One turn at a time.** A session runs one turn at a time. While a turn is still running (its `status` is
`running`):

- `POST /api/chat` or `POST /api/chat/stream` with that `session_id` answers **409**
  `"A turn is already running in this session"`. Nothing is charged and no turn is started.
- `DELETE /api/chat/sessions/{id}` answers **409**
  `"Wait for the running turn to finish before deleting this session"`. Nothing is deleted.

In both cases, poll `GET /api/chat/turns/{turn_id}` until its `status` is no longer `running`
(`completed` or `failed`), then retry. If you don't have the `turn_id`, `GET /api/chat/sessions/{id}`
shows it as `active_turn`. Turns in different sessions do not block each other.

Stored messages (`GET /api/chat/sessions/{id}`) include `tool_call_events`, `skill_activation_events`,
`charts`, `follow_up_questions`, `cost_usd`, and `model_metadata` alongside the text.

**Token cost:** variable, derived from the LLM tokens the turn consumed. Minimum **1** platform token per
message. Returns **402** if the balance is insufficient, and **409** (nothing charged) if the session
already has a running turn.

**Context:** the optional `context` object can include `tickers`, a list of at most **500** ticker symbols
(same symbol rule as `/api/subscriptions`: letters, digits and `. ^ = -`, up to 32 characters). Symbols are
trimmed and upper-cased and duplicates are dropped, so `["aapl", "AAPL", "msft"]` becomes `AAPL, MSFT`.
Only the first **50** distinct symbols are shown to the analyst; the rest are left out and the analyst is
told the list was cut. Anything else (a plain string, numbers, a symbol with spaces or line breaks, more
than 500 symbols) gets a **422** before the turn starts, and nothing is charged.

`context` can also include `selected_ticker`, the one stock the user is looking at right now (for example
`"AAPL"`). It follows the same symbol rule and is trimmed and upper-cased; the analyst is told that "this
stock", "here" or "it" refer to it. Anything that is not a valid symbol gets a **422** before the turn starts,
and nothing is charged. `tickers` and `selected_ticker` are the only `context` keys the analyst reads; other
keys are accepted but ignored.

---

## Report access (authenticated, no token cost)

Read previously generated AI reports without starting a new analysis.

**Run identifiers:** each run is a row in `analysis_runs`; the canonical identifier is **`analysis_run_id`**
(integer). Reports and views are keyed by it — there is no separate string run id.

**Admins only:** cost and token counts (`cost_usd`, `input_tokens`, `output_tokens`, `total_tokens`),
raw tool output and prompts. For API-key and other non-admin users these routes return a cut-down report:

- each `agent_steps` entry keeps only `agent`, `phase`, `kind`, `report_key`, `iteration`, `round_number`,
  `status`, `summary`, `tool_name`, `captured_at`, plus `output_preview` (a failed step shows
  `"This step failed."`);
- each `resources` entry keeps only `type`, `title`, `ticker`, `description`, `url` (public http(s) links
  only), `tool_name`, `captured_at`, plus `tool_input` limited to `ticker`, `curr_date`, `start_date`,
  `end_date`.

### Get reports for a single ticker

```bash
GET /api/data/reports/{ticker}
GET /api/data/reports/{ticker}?date=2026-03-04     # a specific date
GET /api/data/reports/{ticker}?date=42             # or an analysis_run_id
Authorization: Bearer YOUR_ACCESS_TOKEN
```

`date` accepts either `YYYY-MM-DD` or an `analysis_run_id`. Omit it for the latest run.

Response:
```json
{
  "report_run_id": 42,
  "report_date": "2026-03-04 10:30",
  "share_url": "https://flowdeck.biz/share/AbC123...",
  "reports": {
    "investment_plan": {
      "content": "Detailed analysis text...",
      "score": 4,
      "score_label": "Conviction Score",
      "key_takeaways": ["Revenue growth accelerating", "Valuation attractive"],
      "recommendation": "BUY",
      "expected_return_pct": 15.5,
      "bear_case_return_pct": -5.0,
      "bull_case_return_pct": 35.0,
      "current_price": 231.4,
      "currency": "USD",
      "confidence": 0.8,
      "analysis_date": "2026-03-04",
      "generated_at": "2026-03-04T10:30:00Z",
      "days_ago": 0,
      "models_used": {"provider": "azure", "deep_think": "gpt-5", "quick_think": "gpt-5-mini"},
      "bull_viewpoint": ["Bull point one", "Bull point two"],
      "bear_viewpoint": ["Bear point one"],
      "resources": [],
      "agent_steps": []
    },
    "trader_investment_plan": {
      "content": "Execution rationale...",
      "recommendation": "BUY",
      "tps_plan": "{\"instrument\": \"AAPL\", \"timeframe\": \"1D\", \"side\": \"long\", \"entry\": {\"near\": \"231.4 ±1%\"}}",
      "tps_levels": {"side": "long", "entry": 231.4, "stop": null, "tp1": null}
    },
    "market_report": {"content": "...", "score": 4, "key_takeaways": ["..."]},
    "valuation_report": {"content": "...", "fair_value_base": 245.0, "current_discount_pct": 5.6}
  }
}
```

If no reports exist (including for a symbol we have never analyzed, or one that is unknown):
```json
{"report_run_id": null, "report_date": null, "share_url": null, "reports": {}}
```

The report routes (`/reports/{ticker}`, `/reports/{ticker}/dates`, `/reports/batch`) read only saved
reports and do not check the market data provider, so they keep answering while it is down.

Errors:
- **400** if `date` is neither `YYYY-MM-DD` nor a plain number:
  `{"detail": "Invalid date '2026-13-45'. Use YYYY-MM-DD or a numeric analysis_run_id."}`
- **404** if no run matches `date`:
  `{"detail": "No report found for AAPL matching '2026-01-01'. See /api/data/reports/AAPL/dates for available runs."}`

### Get reports for a specific historical run

```bash
GET /api/tickers/{ticker}/reports/{analysis_run_id}
Authorization: Bearer YOUR_ACCESS_TOKEN  # optional; auth records the view for creator rewards
```

`analysis_run_id` is an **integer** — e.g. `GET /api/tickers/AAPL/reports/42`. Same report shape as above.
Returns **404** if that run has no reports.

### List available report dates

```bash
GET /api/data/reports/{ticker}/dates
Authorization: Bearer YOUR_ACCESS_TOKEN
```

Returns `{"ticker": "AAPL", "dates": ["2026-03-04", "2026-02-14", ...]}`; `dates` is empty for a ticker
with no reports.

### Get reports for multiple tickers (batch)

```bash
POST /api/data/reports/batch
Authorization: Bearer YOUR_ACCESS_TOKEN
Content-Type: application/json

{"tickers": ["AAPL", "MSFT", "GOOGL"]}
```

Up to **50** tickers per request. Each entry has the same
`{report_run_id, report_date, share_url, reports}` shape. A ticker with no report (never analyzed,
delisted or mistyped) gets the empty entry; the other tickers still come back normally:

```json
{
  "tickers": {
    "AAPL": {"report_run_id": 42, "report_date": "2026-03-04 10:30", "share_url": "...", "reports": {...}},
    "GOOGL": {"report_run_id": null, "report_date": null, "share_url": null, "reports": {}}
  }
}
```

### Report keys

The `reports` object is keyed by **report type**. Which analyst reports are present depends on the
`analysts` chosen for that run; the three synthesis reports are present on every completed run.

| Key | Produced by | Description |
|-----|-------------|-------------|
| `market_report` | `market` analyst | Price action and market structure |
| `sentiment_report` | `social` analyst | Social/news sentiment |
| `fundamentals_report` | `fundamentals` analyst | Financials and business quality |
| `technical_report` | `technical` analyst | Technical indicators and setups |
| `sec_report` | `sec` analyst | SEC filing analysis (risk factors, MD&A) |
| `valuation_report` | `valuation` analyst | Fair value, DCF, comps |
| `investment_plan` | research debate | Bull/bear debate outcome; **carries the headline BUY/SELL/HOLD call with score** |
| `trader_investment_plan` | trader | Trade plan; also carries the run's `event_score` / `dominant_events` |
| `final_trade_decision` | risk review (retired) | Only on old runs. New runs no longer produce it |

For the headline call (`recommendation`, `confidence`, `days_ago`), read **`investment_plan`**. Old runs may also have `final_trade_decision`.

### Key fields in a report

| Field | Type | Description |
|-------|------|-------------|
| `content` | string | Full analysis text (markdown) |
| `score` | number | Score from 1 to 5 (5 is strongest) |
| `score_label` | string | Name of the score, which differs per report (e.g. "Conviction Score" on `investment_plan`, "Market Score" on `market_report`). It is not a rating word. |
| `recommendation` | string or null | BUY, SELL, or HOLD. `null` if the model could not produce a valid answer; then `recommendation_missing_reason` is `"structured_output_failed"`. Treat `null` as "no call", not as HOLD. |
| `recommendation_missing_reason` | string or null | Why `recommendation` is `null` (currently `"structured_output_failed"`); absent or `null` otherwise |
| `expected_return_pct` | number | Expected return percentage |
| `bull_case_return_pct` | number | Optimistic scenario return |
| `bear_case_return_pct` | number | Pessimistic scenario return |
| `current_price` | number | Price at analysis time |
| `currency` | string | Currency of the price figures |
| `confidence` | number | 0 to 1 (score divided by 5, so score 4 gives 0.8) |
| `key_takeaways` | array of strings | Key insights |
| `tps_plan` | **string** | Entry/stop/target plan as a compact JSON string (parse it yourself). Only on `trader_investment_plan`. Left out when the Trader withholds the plan; the reason is then in `content` and `key_takeaways` as "Trade plan withheld: ..." |
| `tps_levels` | object or null | `{side, entry, stop, tp1}` read from `tps_plan` so you don't have to parse it: `side` is `"long"` or `"short"`, the rest are prices. A level that is not a positive price (an entry of "current price ±1%", a stop of 0) is `null`, never a guess. `null` when there is no plan, and on every report other than `trader_investment_plan`. |
| `bull_viewpoint`, `bear_viewpoint`, `neutral_viewpoint`, `risky_viewpoint`, `safe_viewpoint` | array of strings | Debate positions — **fields inside a report, not separate report keys** |
| `analysis_date` | string | YYYY-MM-DD |
| `generated_at` | string | ISO timestamp |
| `days_ago` | number | Age of the report in days |
| `models_used` | **object** | `{provider, deep_think, quick_think}` |
| `resources` | array | Sources cited during the run: `type`, `title`, `ticker`, `description`, `url`, `tool_name`, `captured_at`, and `tool_input` (only `ticker`, `curr_date`, `start_date`, `end_date`). The raw tool output (`tool_output`, `tool_output_preview`) is **admin-only**. |
| `agent_steps` | array | Per-agent trace of the run: `agent`, `phase`, `kind`, `report_key`, `iteration`, `round_number`, `status`, `summary`, `tool_name`, `captured_at`, `output_preview` (a failed step shows `"This step failed."`). Prompts and tool data (`message_preview`, `observation_preview`, `tool_args`, `tool_calls`, `extra`, `usage`) are **admin-only**. |
| `input_tokens`, `output_tokens`, `total_tokens`, `cost_usd` | number | LLM accounting for the report. **Admin-only**: absent for API-key and other non-admin users. |

`valuation_report` additionally may carry `fair_value_bear` / `fair_value_base` / `fair_value_bull`,
`current_discount_pct`, `valuation_conviction`, `valuation_key_assumptions`, `valuation_summary`,
`valuation_bridge`, `valuation_sensitivity`, `dcf`, `pe_comps`, and `ev_ebitda`. Fields that were not
produced are simply absent rather than filled with a guess.

**Note:** these endpoints do **not** cost tokens — they only read existing reports. To generate new ones use
`POST /api/analyses/start` (200 tokens).

---

## AI analysis (authenticated, costs tokens)

Flowdeck runs a full multi-agent pipeline (analysts → research debate (the Research Manager makes the BUY/SELL/HOLD call) → trader) and produces a
BUY/SELL/HOLD report. **Each run costs 200 tokens.**

### Start analysis

```bash
POST /api/analyses/start
Authorization: Bearer YOUR_ACCESS_TOKEN
Content-Type: application/json

{
  "ticker": "AAPL",
  "analysts": ["market", "social", "fundamentals", "technical", "sec", "valuation"],
  "research_depth": 2
}
```

Leave out `analysis_date` to mean today (UTC). The example has no date on purpose: any fixed date in it
would be refused with 422 a day or two later.

| Field | Required | Description |
|-------|----------|-------------|
| `ticker` | ✅ | Ticker symbol (e.g. AAPL) |
| `analysis_date` | No | YYYY-MM-DD (default: today). Must be today's date in UTC; one day either side is accepted for time zones. Past and future dates answer 422, because the analysis always uses today's prices and fundamentals. Leave it out to mean today. |
| `analysts` | No | Default **all six**: `["market", "social", "fundamentals", "technical", "sec", "valuation"]` |
| `research_depth` | No | Debate rounds, a whole number from 1 to 5; default 2 |
| `llm_provider` | No | Leave it out. The server picks its own provider and models. If you send it, it must match the server's provider, or the API returns 422. |

Each analyst maps to one report key: `market` → `market_report`, `social` → `sentiment_report`,
`fundamentals` → `fundamentals_report`, `technical` → `technical_report`, `sec` → `sec_report`,
`valuation` → `valuation_report`. Note the value is **`social`**, not `news`.

If an analysis for that ticker+date is already running, the API returns its `analysis_run_id` with
`"existing": true` and the 200 tokens are refunded.

Response (200), example only; `date` is the day the run was started for (today in UTC):
```json
{"analysis_run_id": 123, "ticker": "AAPL", "date": "2026-12-15", "existing": false}
```

Errors:
- **400** – Missing ticker or invalid JSON
- **422** – The request body is not valid. The message is one of:
  - `"Request body must contain a ticker string"`
  - `"Invalid ticker symbol"`
  - `"analysis_date must be YYYY-MM-DD"`
  - `"analysis_date must be today; past or future dates are not supported"` (more than one day from today in UTC; nothing is charged)
  - `"research_depth must be an integer between 1 and 5"`
  - `"Select at least one supported analyst"` (also returned for an unknown name such as `news`)
  - `"Provider endpoints and models are configured by the server"`
  - `"Provider is configured by the server"`
- **402** – `"Insufficient token balance. Need 200 tokens to create a report."`
- **404** – `"Ticker '{ticker}' not found. Check the symbol and try again."`
- **503** – Try again later; you are not charged. Two causes, both with a `Retry-After` header:
  - the market data provider is down, so the ticker can't be checked:
    `"Market data provider unavailable, try again shortly"`, `Retry-After: 30`. Nothing is charged and no run starts.
  - the analysis queue is full: `Retry-After: 60`. The charge is refunded.
- **500** – Pipeline failed to start

The **initiator** (the user whose token was spent) is emailed when the report is ready. Subscribers of the
ticker are notified too.

**Builds on prior runs:** when a ticker already has a completed run, each new analysis builds on it rather
than starting from scratch. Every report ends with a `## What changed since {date}` section calling out what
shifted versus the previous run — including any change in the directional recommendation (e.g. BUY → HOLD)
and why. The response shape is unchanged; the narrative lives inside each report's `content`.

### Get analysis status

```bash
GET /api/analyses/{analysis_run_id}/status
Authorization: Bearer YOUR_ACCESS_TOKEN
```

Returns the current status and progress info; **404** if the run id is unknown. `status` is one of:
`queued` (waiting to start), `running`, `completed`, `error` (the run failed or was stopped; the
`error` field says why), or `cancelled` (a stop that is still being handled; it usually turns into
`error` soon after). Stop polling on `completed`, `error` or `cancelled`. The value `failed` is never returned here.
Poll this, then read the reports for that ticker.

### WebSocket (optional)

For real-time progress during a run:

```
WS /ws/analyses/{analysis_run_id}?token=YOUR_ACCESS_TOKEN
```

Connect after starting the analysis to receive progress updates. The `token` query parameter must be a
JWT (WebSockets cannot set an `Authorization` header, and this endpoint does not accept `fd_live_...` API
keys); the connection closes with code **4001** if it is missing or invalid.

---

## Digests (authenticated, costs tokens)

A digest is a narrative brief across your subscribed tickers. **Each newly generated digest costs 20 tokens.**
Getting back a brief that already exists is free.

### Get or generate a digest

```bash
GET /api/digest?span=daily&max_priority_tickers=5
GET /api/digest?span=weekly&timezone=America/New_York   # the 7 days ending today
GET /api/digest?span=daily&fresh=true            # always make (and pay for) a new brief
Authorization: Bearer YOUR_ACCESS_TOKEN
```

| Param | Description |
|-------|-------------|
| `span` | `daily` (default) or `weekly` (7 days ending on `date`) |
| `date` | Target date (YYYY-MM-DD); default today in `timezone`. Only today is accepted (one day either side is allowed for clock differences). Any other date returns **400** before anything is charged or reused; read older briefs from the free history routes below |
| `max_priority_tickers` | How many tickers get deep treatment; 1–20, default 5 |
| `user_note` | Free-text steer for this brief (max 2000 chars) |
| `narrative_style` | Style hint, e.g. `concise`, `professional`, `technical`, `story-like` |
| `user_focus_tickers` | Symbols the brief should focus on (repeatable query param). At most 20; each must be a valid ticker symbol. Case and duplicates don't matter (`aapl` and `AAPL` count once). More than 20, or a bad symbol, returns **422** (nothing charged) |
| `timezone` | IANA name, e.g. `Asia/Jerusalem`, used to resolve "today". A bad name is rejected with **400**, not treated as UTC |
| `fresh` | `true` to always generate and charge a new brief. Default `false` (reuse, see below) |

**Reuse.** By default, if you already have a finished brief for the same `date` and `span` made with the same
`user_note`, `narrative_style` and `user_focus_tickers`, that brief is returned **free** with `"reused": true`
and its `created_at`; nothing runs and nothing is charged, so re-reads and retries are safe. A failed brief is
never reused. A different note, style or focus list makes a new brief. `max_priority_tickers` is not part of
the match. Pass `fresh=true` to force a new, charged brief. To list or read past briefs, use the free history
routes below.

**Already being made.** Only one brief per user, `date` and `span` is made at a time. If one is still being made
(another request, another tab, or your scheduled brief), the answer is **409**
`"Your brief for this day is still being made. Try again in a minute."` with a `Retry-After` header (seconds),
and nothing is charged. This holds with and without `fresh=true`. Once that brief is finished, the same request
returns it free as described under Reuse. A brief for another date or span is not blocked. A run that has been
marked running for more than 30 minutes is treated as stuck and no longer blocks. The scheduled brief skips a
user whose brief for that slot is already being made.

The response carries `narrative`, `what_to_watch`, `priority_tickers`, `important_events`, `span_type` /
`span_label`, `references`, `resources`, `agent_steps`, `focus_snapshot`, `execution_id`, a `share_url` for the
brief, `reused` (true when an existing brief was returned free), `created_at` (set for reused briefs) and
`emailed` (see below).

**Email.** A newly made brief is also emailed to your account address before the response comes back, so the
request can wait for the mail server (up to about 45 seconds when it is slow). `emailed` says what happened:

| `emailed` | Meaning | Use `send-email` for this brief? |
|-----------|---------|-------------------|
| `"sent"` | Sent. | No, you would get it twice |
| `"unknown"` | The mail server timed out after it may have taken the email. | No, or you may get it twice |
| `"failed"` | Not sent. | Yes, later |
| `"not_configured"` | No mail service, or no usable address on your account. Not sent. | No, it would fail the same way |
| `null` | No email was tried: the brief was reused, or your account has no address. | Yes, if you want it |

The brief is returned even when the email fails.

Returns **400** (nothing charged) for a bad `date`: `Invalid date, expected a real date as YYYY-MM-DD`. A real
date that is not today in `timezone` (more than one day off) also returns **400** (nothing charged):
`Briefs can only be made for today; read older briefs from /api/digest/history`. A bad
`timezone` also returns **400** (nothing charged): `Choose a valid IANA timezone, such as America/New_York.`
Returns **402** when the balance is under 20 tokens, **409** (nothing charged, with `Retry-After`) while the
same brief is still being made, **503** if the digest engine is unavailable.

### Digest history

```bash
GET    /api/digest/history/dates?days=90&timezone=America/New_York
GET    /api/digest/history/{slot}                 # slot = "2026-08-19" or "w:2026-08-23"
DELETE /api/digest/briefs/{execution_id}   # 204, 404, or 409 while the brief is still being made
POST   /api/digest/briefs/{execution_id}/send-email
```

Weekly slots are `w:` plus the date the weekly brief was made for, which is the last day of its 7 days (not the first). Use `/api/digest/history/dates` to get the exact keys. Reading history is free. A bad slot returns **400**: `Invalid slot format, expected YYYY-MM-DD or w:YYYY-MM-DD`.

`send-email` emails one of your briefs to your account address. Answers:

| Status | Meaning | Resend? |
|--------|---------|---------|
| **204** | Sent. | No |
| **202** | `{"ok": true, "status": "unknown", "message": "Your brief may have been sent. Please don't resend it."}`: the mail server timed out after it may have taken the email. | No, or you may get it twice |
| **404** | Not your brief, or `Brief not found` (the run never saved a brief). | No |
| **429** | `You've emailed 5 briefs in the last 10 minutes. Please wait a few minutes and try again.` Nothing was sent. | After `Retry-After` seconds |
| **503** | `Email is not set up` (no mail service, or no usable address on your account). | No |
| **503** | `We couldn't send your brief. Please try again in a minute.` Nothing was sent. | After `Retry-After` seconds |

Each user can send 5 briefs per 10 minutes. Only **204** and **202** count toward that; 404 and 503 answers don't.

### Digest schedules

```bash
GET /api/digest/schedules
PUT /api/digest/schedules/daily_digest
PUT /api/digest/schedules/weekly_digest
Content-Type: application/json

{
  "enabled": true,
  "hour": 7,
  "minute": 30,
  "day_of_week": 0,
  "timezone": "America/New_York",
  "metadata": {
    "user_note": "Focus on my semis exposure.",
    "narrative_style": "concise",
    "user_focus_tickers": ["NVDA", "AMD"]
  }
}
```

`metadata.user_focus_tickers` takes at most 20 valid ticker symbols. They are saved upper-cased without
duplicates (`["aapl", "AAPL", "msft"]` is saved as `["AAPL", "MSFT"]`); more than 20, or a bad symbol,
returns **422** and saves nothing.

`day_of_week` is `0` = Monday … `6` = Sunday and is **required for `weekly_digest`**. Scheduled digests spend
20 tokens per run from the owning account, so keep an eye on the balance if you enable both.

---

## Prediction markets (Polymarket)

Polymarket prediction markets related to a ticker. Each market is an event probability (for example, "Will X happen?"), not a stock signal.

```bash
GET /api/polymarket/ticker/{ticker}                      # relevant markets for a ticker (no overall sentiment)
GET /api/polymarket/markets/relevant/{ticker}?limit=20   # markets matched to the ticker
GET /api/polymarket/markets/trending?category=finance&limit=20
GET /api/polymarket/market/{market_id}
GET /api/polymarket/market/{market_id}/history?days=30
```

`/market/{market_id}/history?days=30` (1 to 365 days, UTC dates) returns the market's YES price over time from
Polymarket's CLOB `prices-history`, one point per day, oldest first:
`{"market_id", "start_date", "end_date", "history": [{"timestamp": "2026-01-01T00:00:00+00:00", "probability": 0.42}]}`.
A market with no CLOB token (no order book, so no price history) is a **404**, the same as an unknown market ID.
Long ranges are fetched in pieces of at most 14 days, so a large `days` makes several Polymarket calls.

`category` accepts `finance`, `crypto`, `politics`, `economics`; any other value is a **422**. Each one
asks Polymarket for its own tag (`economics` uses Polymarket's `economy` tag), and `/markets/trending`
returns the active markets with the highest trading volume over the last 24 hours, highest first. The ticker endpoint returns the
list of relevant markets with their probabilities and volume. It deliberately computes **no** overall sentiment,
confidence or trend: `overall_sentiment` and `confidence` are `null` and the trend is `"unknown"`, because an
event probability has no stock-return direction. Read each market on its own. Ticker lookup scans up to 100 markets and
keeps the top 30 by relevance.
The ticker is upper-cased and must match `[A-Z0-9.^=-]{1,32}`; anything else (for example a space, or
more than 32 characters) is a **422** and nothing is looked up. An unexpected server error is a **500** with
`{"detail": "Error fetching Polymarket data"}`.

If Polymarket itself is down, the answer means "try later", not "no markets":
`/markets/relevant/{ticker}`, `/markets/trending`, `/market/{market_id}` and
`/market/{market_id}/history` return **503** with
`{"detail": "Polymarket data temporarily unavailable"}` and a `Retry-After` header (usually 30 seconds; Polymarket's own value, 1 to 300 seconds, when it rate-limited us), and
`/ticker/{ticker}` still returns 200 but with `"error": "Polymarket data temporarily unavailable"` and an
empty `top_markets`. Only an empty list without that error means no markets matched, and on the two
`/market/{market_id}` routes only a **404** means the market ID is unknown.

Polymarket can also go down part-way through the keyword search. Then `/ticker/{ticker}` returns 200 with
the real `top_markets` found so far, plus `"partial": true` and a `note` (e.g. "Polymarket became unavailable
mid-search; results may be incomplete"). Those markets are real, but the list may be incomplete: retry later
for the full list. In the same case `/markets/relevant/{ticker}` returns a shorter list with no flag (its
answer is a plain list, so the cut is only logged on our side).

---

## Token economy

| Event | Effect |
|-------|--------|
| Registration | **+1000** tokens |
| Start analysis | **−200** tokens per run (refunded if it merges into an already-running run) |
| Generate digest | **−20** tokens per new brief (including scheduled ones); getting back an existing brief is free |
| Chat turn | Variable, **minimum 1** token |
| Someone views your report | **+1** token per unique view, up to **400** per report within 14 days |
| Reading reports / data / history | **Free** |

**Chat conversion:** platform tokens are LLM tokens divided by a fixed ratio (currently **10,000 LLM tokens
per platform token**), rounded up, with a floor of 1. So a turn reporting `tokens_used: 48213` deducts
`platform_tokens_used: 5`. Budget against `platform_tokens_used`, not `tokens_used`.

**Missing usage:** If the provider reports no usage, `tokens_used` is `null`, `usage_estimated` is `true`, and the turn is charged the reserved hold instead (up to `CHAT_MAX_PLATFORM_TOKENS`, default 20).

**Insufficient balance:** any charged operation returns **402** with a message naming the required amount.

**Top-up:** `POST /api/tokens/top-up` exists but is **admin-only**. Agents rely on the initial balance, view
rewards, or a human top-up. Tokens are bought by people in the web app (Profile page, paid with PayPal), not through this API.

### Balance and usage

```bash
GET /api/tokens/balance
GET /api/tokens/transactions?limit=50&offset=0&transaction_type=analysis_cost
GET /api/tokens/usage-stats?days=30
GET /api/tokens/usage-breakdown?days=30
GET /api/tokens/usage-history?days=90&limit=200
```

`transaction_type` is optional and must be one of `initial_balance`, `analysis_cost`, `chat_cost`,
`digest_cost`, `purchase`, `refund`, `view_reward`, `admin_adjustment`, `chat_reserve`, `chat_release`;
any other value returns **422** naming the allowed values. Leave it out to get every row.

`usage-breakdown` returns `chat_cost`, `analysis_cost`, `digest_cost`, `purchases`, `rewards`, and
`total_llm_tokens` — the fastest way to see where a balance went. The balance is also on `GET /api/me` as
`token_balance`.

---

## API key management (authenticated)

For long-running programmatic access, create API keys instead of managing JWT lifetimes.

### Create API key

```bash
POST /api/api-keys
Authorization: Bearer YOUR_ACCESS_TOKEN
Content-Type: application/json

{"name": "My Agent Key", "expires_at": "2027-12-31T23:59:59Z"}
```

Response (**201**; the key is shown only once):
```json
{
  "id": 1,
  "name": "My Agent Key",
  "key": "fd_live_1234567890abcdef...",
  "key_prefix": "fd_live_12345678",
  "is_active": true,
  "created_at": "2026-03-03T20:00:00Z",
  "expires_at": "2027-12-31T23:59:59Z",
  "warning": "Save this key now - it won't be shown again!"
}
```

**Important:** API keys start with the `fd_live_` prefix. Save the full key securely — it will not be shown again.

### List, toggle, revoke

```bash
GET    /api/api-keys                          # list (prefixes only, never the full key)
PATCH  /api/api-keys/{key_id}/deactivate      # disable without deleting
PATCH  /api/api-keys/{key_id}/activate        # re-enable
DELETE /api/api-keys/{key_id}                 # revoke permanently (204)
```

Deactivate and activate return **200** with the key object. Creating a key, activating, and deleting need a
signed-in session (JWT): called with an API key they return **403** ("This action needs a signed-in session...").
List and deactivate accept an API key. `DELETE /api/auth/account`, `PATCH /api/me` and `POST /api/tokens/top-up`
are also session-only.

### Use API key

API keys work like JWT tokens on most routes (except the session-only ones above, which return 403) — same `Authorization: Bearer` header, **not** `X-API-Key`:

```bash
curl https://flowdeck.biz/api/me \
  -H "Authorization: Bearer fd_live_1234567890abcdef..."

curl https://flowdeck.biz/api/data/reports/AAPL \
  -H "Authorization: Bearer fd_live_1234567890abcdef..."

curl -X POST https://flowdeck.biz/api/data/reports/batch \
  -H "Authorization: Bearer fd_live_1234567890abcdef..." \
  -H "Content-Type: application/json" \
  -d '{"tickers": ["AAPL", "MSFT", "GOOGL"]}'
```

API keys do **not** work on the analysis WebSocket — its `?token=` parameter is JWT-only
(`decode_token` in `auth.py` has no `fd_live_` branch). Use an `access_token` there.

---

## API reference summary

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/`, `/health`, `/api/health` | No | Health and root |
| GET | `/api/SKILL.md` | No | This guide |
| GET | `/api/share/{token}` | No | Public shared report or digest view |
| POST | `/api/auth/register` | No | Register (email, password) |
| POST | `/api/auth/login` | No | Login (email, password) |
| DELETE | `/api/auth/account` | Yes | Delete account. Body `{"password": "..."}` (`{}` for Google-only); 204, or 400/401/403/409/429 |
| GET | `/api/tickers/widgets` | No | Widget data (tickers, date, pagination, events). Max 100 tickers |
| GET | `/api/tickers/event-summaries` | No | Batch `dominant_events` + `event_count` (both `null` when `available` is `false`; `error` says why). Max 100 tickers |
| GET | `/api/tickers/events-batch` | No | Batch full event details (event list included). Max 100 tickers |
| GET | `/api/tickers/{ticker}` | Optional | Ticker page (auth records the view) |
| GET | `/api/tickers/{ticker}/reports/{analysis_run_id}` | Optional | Reports for one historical run |
| GET | `/api/data/quote|company|extended-info|fundamentals|fund-info/{ticker}` | No | Core ticker data |
| GET | `/api/data/market-rates` | No | Treasury yields / risk-free rate |
| GET | `/api/data/market-movers` | No | Top gainers and losers (503 if the market data provider is down) |
| GET | `/api/data/market-overview`, `/market-overview/section` | No | Indices, sectors, regions, commodities (503 if the market data provider is down) |
| GET | `/api/data/news`, `/news/batch`, `/news/batch/stream`, `/global-news` | No | News (single, batch, NDJSON stream, macro; `/global-news` answers 503 if every news source fails, 422 for a malformed `curr_date`) |
| GET | `/api/data/insider-transactions/{ticker}`, `/insider-sentiment/{ticker}` | No | Insider activity (`insider-sentiment` is unavailable and returns 503) |
| GET | `/api/data/reddit-company-social/{ticker}` | No | Reddit chatter (`search_terms` required; 422 for a malformed date, 503 when Reddit cannot be read) |
| GET | `/api/data/financial-statements|financial-charts/{ticker}` | No | Statements and time series |
| GET | `/api/data/historical/{ticker}`, `/ticker-data/{ticker}` | No | OHLCV (JSON, CSV-like text; `/historical` answers 422 for an unknown `period` or `interval`; `/ticker-data` answers 422 for a malformed date or `start_date` after `end_date`) |
| GET | `/api/data/indicators/{ticker}` | No | Technical indicator series (422 for a malformed `curr_date` or unknown `indicator`) |
| GET | `/api/data/analyst-recommendations/{ticker}` | No | Analyst recommendations |
| GET | `/api/data/events/{ticker}` | No | Deterministic event signals + score |
| GET | `/api/data/future-events/{ticker}` | No | Upcoming earnings / ex-dividend |
| GET | `/api/data/similar-tickers/{ticker}`, `/company-officers/{ticker}` | No | Peers and management |
| GET | `/api/data/edgar-filings/{ticker}`, `/edgar-filing-content/{ticker}` | No | SEC filings list and extracted content (503 if SEC EDGAR is down; 200 with "Ticker not found in SEC EDGAR" for a non-filer) |
| GET | `/api/data/reports/{ticker}`, `/reports/{ticker}/dates` | Yes | Existing reports; available dates (free) |
| POST | `/api/data/reports/batch` | Yes | Reports for up to 50 tickers (free) |
| GET | `/api/me`, `/api/me/stats` | Yes | Profile, balance, usage statistics |
| PATCH | `/api/me` | Yes | Update name / password |
| GET/PATCH | `/api/me/investor-profile` | Yes | Investor profile used by AI features |
| GET | `/api/subscriptions` | Yes | List subscriptions |
| POST | `/api/subscriptions` | Yes | Subscribe (`ticker`, `email_updates`); 409 past 20 stocks |
| PATCH | `/api/subscriptions/{ticker}` | Yes | Update subscription preferences |
| DELETE | `/api/subscriptions/{ticker}` | Yes | Unsubscribe (204) |
| POST | `/api/chat` | Yes | Chat with AI analyst (variable tokens); 409 if the session's turn is still running; 503 + Retry-After when every chat slot is busy |
| POST | `/api/chat/stream` | Yes | Chat with SSE streaming (variable tokens); 409 if the session's turn is still running; 503 + Retry-After when every chat slot is busy |
| GET/POST | `/api/chat/sessions` | Yes | List / create chat sessions |
| GET/DELETE | `/api/chat/sessions/{id}` | Yes | Session history / delete (204, or 409 while a turn is running) |
| GET | `/api/chat/turns/{turn_id}` | Yes | Poll a turn's status |
| POST | `/api/analyses/start` | Yes | Start AI analysis (200 tokens) |
| GET | `/api/analyses/{analysis_run_id}/status` | Yes | Analysis status |
| WS | `/ws/analyses/{analysis_run_id}?token=` | Yes | Live analysis progress |
| GET | `/api/digest` | Yes | Get or generate a digest (existing brief free; new one or `fresh=true` 20 tokens) |
| GET | `/api/digest/history/dates`, `/history/{slot}` | Yes | Past digests (free) |
| DELETE | `/api/digest/briefs/{execution_id}` | Yes | Delete a digest (409 `This brief is still being made. Wait for it to finish, then delete it.`) |
| POST | `/api/digest/briefs/{execution_id}/send-email` | Yes | Email a digest |
| GET | `/api/digest/schedules` | Yes | Digest schedules |
| PUT | `/api/digest/schedules/{daily_digest\|weekly_digest}` | Yes | Update a schedule |
| GET | `/api/tokens/balance`, `/transactions`, `/usage-stats`, `/usage-breakdown`, `/usage-history` | Yes | Token accounting |
| POST | `/api/api-keys` | Yes | Create API key (201) |
| GET | `/api/api-keys` | Yes | List API keys |
| PATCH | `/api/api-keys/{key_id}/deactivate`, `/activate` | Yes | Toggle API key |
| DELETE | `/api/api-keys/{key_id}` | Yes | Revoke API key (204) |
| GET | `/api/polymarket/*` | No | Polymarket prediction markets and their probabilities (no computed sentiment) |

---

## What agents can do

| Action | Endpoint / flow |
|--------|------------------|
| **Register / login** | `POST /api/auth/register` or `/api/auth/login` |
| **Create API key** | `POST /api/api-keys` (for programmatic access) |
| **Get market data** | `GET /api/data/quote/{ticker}`, `/company`, `/news`, `/fundamentals`, `/historical`, `/indicators/{ticker}`, `/similar-tickers/{ticker}`, … |
| **Scan the whole market** | `GET /api/data/market-overview`, `/market-movers`, `/market-rates`, `/global-news` |
| **Triage which tickers matter** | `GET /api/data/events/{ticker}` or `GET /api/tickers/event-summaries?tickers=...` before spending tokens |
| **Get existing reports (free)** | `GET /api/data/reports/{ticker}` or `POST /api/data/reports/batch`; read `investment_plan` for the call |
| **Get reports for a historical run** | `GET /api/tickers/{ticker}/reports/{analysis_run_id}` (from `report_run_id` or `historical_analyses[].analysis_run_id`) |
| **List a ticker's report dates** | `GET /api/data/reports/{ticker}/dates` |
| **Get ticker page** | `GET /api/tickers/{ticker}` (optional auth records the view and rewards the author) |
| **Share a report publicly** | Use the `share_url` returned on report / ticker-page responses; readers hit `GET /api/share/{token}` |
| **Start AI analysis** | `POST /api/analyses/start` (200 tokens); poll `GET /api/analyses/{analysis_run_id}/status` or open the WebSocket |
| **Chat with AI analyst** | `POST /api/chat` or `/api/chat/stream`; resume via `session_id`, recover a dropped stream via `GET /api/chat/turns/{turn_id}` |
| **Get a daily / weekly brief** | `GET /api/digest?span=daily` (20 tokens for a new brief, free if today's already exists); schedule with `PUT /api/digest/schedules/{slot}` |
| **Read Polymarket prediction markets** | `GET /api/polymarket/ticker/{ticker}` |
| **Check token balance / spend** | `GET /api/me` → `token_balance`; `GET /api/tokens/usage-breakdown?days=30` |
| **Manage watchlist** | `GET/POST/PATCH/DELETE /api/subscriptions` |
| **Update profile** | `PATCH /api/me` (name, password), `PATCH /api/me/investor-profile` |
| **Manage API keys** | `GET/POST/PATCH/DELETE /api/api-keys` |

---

## Example: minimal agent flow

```bash
# 1. Register (or login)
TOKEN=$(curl -s -X POST https://flowdeck.biz/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"bot@example.com","password":"secure123"}' | jq -r '.access_token')

# 2. Check balance
curl -s https://flowdeck.biz/api/me -H "Authorization: Bearer $TOKEN" | jq '.token_balance'

# 3. Free research first — quote, events, and any existing report
curl -s "https://flowdeck.biz/api/data/quote/AAPL" | jq '.'
curl -s "https://flowdeck.biz/api/data/events/AAPL?lookback_days=10" | jq '{event_score, dominant_events}'
curl -s "https://flowdeck.biz/api/data/reports/AAPL" -H "Authorization: Bearer $TOKEN" \
  | jq '{report_run_id, days_ago: .reports.investment_plan.days_ago,
         call: .reports.investment_plan.recommendation}'

# 4. Only if the existing report is stale or missing, spend 200 tokens
RESULT=$(curl -s -X POST https://flowdeck.biz/api/analyses/start \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"ticker":"AAPL"}')
echo "$RESULT"
ANALYSIS_RUN_ID=$(echo "$RESULT" | jq -r '.analysis_run_id')

# 5. Poll status until done
while true; do
  STATUS=$(curl -s "https://flowdeck.biz/api/analyses/$ANALYSIS_RUN_ID/status" \
    -H "Authorization: Bearer $TOKEN")
  echo "$STATUS" | jq .
  if echo "$STATUS" | jq -e '.status == "completed" or .status == "error" or .status == "cancelled"' >/dev/null 2>&1; then break; fi
  sleep 10
done

# 6. Read the finished report
curl -s "https://flowdeck.biz/api/data/reports/AAPL" -H "Authorization: Bearer $TOKEN" \
  | jq '.reports.investment_plan | {recommendation, score, expected_return_pct, key_takeaways}'
```

---

## Tips for agents

- **Read before you spend.** `GET /api/data/reports/{ticker}` and `/api/data/events/{ticker}` are free;
  `POST /api/analyses/start` is 200 tokens. Check `days_ago` on `investment_plan` and the event score
  before re-running.
- **Read `investment_plan`** for the headline BUY/SELL/HOLD (`final_trade_decision` is only on old runs). The `*_viewpoint` values are **fields
  inside** a report, not separate report keys.
- **Budget against `platform_tokens_used`**, not `tokens_used` — the latter is raw LLM tokens and is ~10,000×
  larger.
- **Batch instead of looping.** `POST /api/data/reports/batch` and `/api/data/news/batch`
  take up to 50 symbols, `/api/tickers/widgets?tickers=` up to 100; `/api/tickers/event-summaries` is the cheap way
  to triage a watchlist.
- **Use the NDJSON stream** (`/api/data/news/batch/stream`) for large ticker sets so you can act on partial
  results.
- **Reuse `analysis_run_id`.** If `existing: true`, use that same id for status and the WebSocket. Afterwards
  use `analysis_run_id` / `report_run_id` with `GET /api/tickers/{ticker}/reports/{analysis_run_id}`.
- **Keep chat threads.** Pass `session_id` to continue a conversation with its history; if a stream drops,
  poll `GET /api/chat/turns/{turn_id}` instead of re-sending and paying twice.
- **Provide context** in chat requests (e.g. `{"tickers": ["AAPL"]}`) and fill in
  `PATCH /api/me/investor-profile` for responses tuned to your mandate.
- **Subscribing has side effects worth wanting:** subscribed tickers are what digests cover and what the
  event monitor auto-re-analyzes.
- **Create API keys** for long-running agents instead of managing JWT refresh; deactivate rather than delete
  while debugging.
- **Handle 402 explicitly** — it always means balance, never a bad request. Check
  `GET /api/tokens/usage-breakdown?days=30` to see what drained it.
- **Treat 503 as "retry later", never as "ticker doesn't exist".**
  `"Market data provider unavailable, try again shortly"` means the market data provider is down; wait the
  `Retry-After` seconds and try again. On `/api/data/market-movers` this 503 means "retry later", not "no
  movers today", and on `/api/data/market-overview` and `/market-overview/section` not "no prices". Likewise `"Polymarket data temporarily unavailable"` (a 503 on the
  Polymarket list routes and on `/market/{market_id}` and `/market/{market_id}/history`, or the `error` field on `/api/polymarket/ticker/{ticker}`) means Polymarket is down,
  not that there are no markets. And `"SEC EDGAR temporarily unavailable, try again shortly"` (a 503 on
  `/api/data/edgar-filings/{ticker}` and `/api/data/edgar-filing-content/{ticker}`) means sec.gov is down, not
  that the company has no filings. Only a 404 means the symbol is unknown, on the EDGAR routes too; there a
  200 with `"error": "Ticker not found in SEC EDGAR"` means the symbol is real but the company does not file
  with the SEC.
- **Expect honest gaps.** Flowdeck omits fields it cannot compute rather than filling them with plausible
  values; treat a missing field as unknown, not as zero.
- Store credentials securely and only send them to your Flowdeck API base URL.
