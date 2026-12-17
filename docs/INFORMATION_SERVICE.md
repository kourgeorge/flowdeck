# Information Fetcher Service

The **Information Fetcher Engine** is a single service that fetches data from different sources (yfinance, news vendors, fundamentals, etc.) and exposes a unified REST API. Both the **dashboard UI** and **AI agents** use this API so they see the same data.

## API layer

| Prefix | Role |
|--------|------|
| `/api/data/*` | **Canonical raw market data** – single source of truth for UI and programmatic access |

## Endpoints

The full, up-to-date list of endpoints is in the Data API section of `backend/SKILL.md` (also served at `GET /api/SKILL.md`) and on the `/api/docs` page. It is not repeated here, so the two can't drift apart.

One route is worth naming because agents use it:

| Method | Path | Description |
|--------|------|-------------|
| GET | `/ticker-data/{ticker}?start_date=...&end_date=...` | OHLCV as CSV-like text (for agents) |

Full URLs: e.g. `GET /api/data/quote/AAPL`.

## Dashboard UI

The UI fetches raw market data from `/api/data/*` (quote, news, fundamentals, statements, charts, historical, analyst recs). UI-specific views (widgets, full page) come from `/api/tickers/*`.

## AI agents

When you want agents to use the same data as the dashboard:

1. Start the backend (so the Information API is available).
2. Set the info service URL for the agents:
   - **Environment:** `export INFO_SERVICE_URL=http://localhost:8002`
   - **Config:** In `tradingagents/default_config.py` or your config, set `"info_service_url": "http://localhost:8002"`.

Then the agent tools (`get_news`, `get_ticker_data`, `get_fundamentals`, `get_financial_statements`, `get_financial_charts`, etc.) will call `/api/data/*` instead of local vendor calls.

## Summary

- **Engine:** `backend/services/info_fetcher.py` – single entry point for all fetching.
- **Vendors:** `backend/data_layer/vendors/` – yfinance, Alpha Vantage, etc.
- **API:** `backend/routers/data_api/` – REST routes mounted at `/api/data`, one module per API section.
- **Client:** `ai_engine/tradingagents/datasources/info_service_client.py` – used by agents when `INFO_SERVICE_URL` is set.
