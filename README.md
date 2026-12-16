# Flowdeck

**Flowdeck** is an AI-powered stock analysis platform built for independent investors. It combines real-time market data, multi-agent AI analysis, and a conversational **Trader Copilot** — so you can research stocks, read full AI reports, and ask follow-up questions all in one place.

---

## Features

| Feature | Description |
|---------|-------------|
| **Live Market Data** | Real-time prices, volume, bid/ask, 52-week range, and today's range for any ticker |
| **Multi-Agent AI Analysis** | A committee of specialized AI agents (market, news & sentiment, fundamentals, technical, SEC, valuation) collaborates to produce a BUY / SELL / HOLD recommendation with full reasoning |
| **Transparent Reports** | Eight report tabs per stock — Market, News & Sentiment, Fundamentals, Technical, SEC, Valuation, Research, Trader — so you can read the full AI reasoning, not just the final label |
| **Trader Copilot** | A side-by-side workspace: stock detail panel on the left, AI chat on the right. Ask follow-up questions about any stock while viewing its live data and reports |
| **AI Analyst Agent** | Standalone conversational AI with live access to prices, fundamentals, news, technical indicators, insider activity, and your saved reports. Responses stream in real-time |
| **On-Demand Reports** | Generate fresh AI analysis for any stock, any time — using your token balance |
| **Stock Subscriptions & Dashboard** | Subscribe to stocks and receive email updates when new analysis reports are available. Track your watchlist from a personalized dashboard |
| **Token Economy** | New users receive 1,000 free tokens on sign-up. Additional tokens can be purchased in packs |

---

## Project Structure

```
flowdeck/
├── ai_engine/
│   ├── tradingagents/          # Multi-agent analysis graph (analysts, researchers, trader)
│   └── watchlist_consulting/   # Watchlist deep-research pipeline
├── backend/                    # FastAPI API server
│   ├── main.py
│   ├── models/                 # Pydantic + DB models
│   └── services/               # Business logic (analysis, chat, reports, tokens, email…)
└── frontend/                   # React + TypeScript app (Vite)
    └── src/
        ├── pages/              # Full-page views (Home, Stock, Copilot, Chat, Dashboard…)
        ├── components/         # Reusable UI components
        └── services/           # API clients and type definitions
```

---

## Quick Start

**1. Clone and install**

```bash
git clone <your-repo-url>
cd flowdeck
uv sync                      # recommended: installs the exact versions in uv.lock into .venv
source .venv/bin/activate
```

No `uv`? Use plain pip instead. `requirements.txt` is generated from `uv.lock`, so it pins the same versions:

```bash
python -m venv venv && source venv/bin/activate
# or: conda create -n flowdeck python=3.11 && conda activate flowdeck
pip install -r requirements.txt
```

**2. Configure API keys**

Copy the example env file and fill in your keys:

```bash
cp backend/.env.example backend/.env
```

Required keys:
- `OPENAI_API_KEY` — enough on its own: with `LLM_PROVIDER` unset, chat and analyses both use OpenAI. To use Azure instead, set `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY` (Azure is then picked automatically); for another provider set `LLM_PROVIDER` (e.g. `cerebras` with `CEREBRAS_API_KEY`). Keep only one `LLM_PROVIDER` line in `backend/.env`.
- `JWT_SECRET` — signs login tokens. It must be at least 32 characters, or the backend will not start ("Set JWT_SECRET to a strong random secret of at least 32 characters"). Make one with `openssl rand -hex 32` and paste it into `backend/.env`. Keep it the same across restarts; changing it logs everyone out.

Optional: `ALPHA_VANTAGE_API_KEY` ([free key](https://www.alphavantage.co/support/#api-key)) is a backup source for price history and technical indicators when Yahoo fails. Leave it unset unless you have a real key: any value turns the backup on.

For quick local use only, you can skip `JWT_SECRET` by setting `FLOWDECK_ENV=development`. The backend then makes a random secret each time it starts, so logins are lost on every restart. Do not use this in production.

**3. Run backend and frontend**

```bash
# Terminal 1 — API server (http://localhost:8002), run from the repo root
python backend/run.py

# Terminal 2 — Frontend dev server (http://localhost:3003)
cd frontend && npm install && npm run dev
```

Or use the convenience scripts:

```bash
./scripts/start_flowdeck.sh   # start both
./scripts/stop_flowdeck.sh    # stop both
```

These are for local development. On the production server, run `sudo ./scripts/deploy.sh` after every change; it pulls, builds, restarts and makes both services start on boot (see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#deploy-recommended)).

---

## The Trader Copilot

The **Copilot** (`/copilot`) is a three-panel workspace designed for active research:

```
┌─────────────────┬──────────────────────────────┬──────────────────┐
│  Ticker List    │     Stock Detail Panel        │  AI Copilot Chat │
│  (watchlist)    │  live quote · report tabs     │  streaming · live│
│                 │  fundamentals · news          │  data access     │
└─────────────────┴──────────────────────────────┴──────────────────┘
```

- **Left panel** — your watchlist; add any ticker with the search box
- **Middle panel** — full stock detail: live quote, AI recommendation, all report tabs, fundamentals, news, insider activity
- **Right panel** — AI chat with full context: the selected ticker, all watchlist tickers, live prices, reports, and more

The Copilot chat is context-aware: when you select a ticker, the AI automatically knows which stock you're looking at and can answer questions like *"What are the key risks for NVDA?"* or *"Compare MSFT and GOOGL fundamentals"* without you having to specify the ticker each time.

---

## The AI Analyst Agent

The standalone **AI Analyst Agent** (`/chat`) gives you a full-page conversational interface with the same capabilities as the Copilot chat:

- Live stock quotes and historical data
- AI-generated reports and BUY/SELL/HOLD recommendations
- Fundamentals, balance sheet, cash flow, income statement
- Technical indicators
- Insider transactions and sentiment
- Company and global news
- Your watchlist and portfolio context

Responses stream token-by-token. Each message shows the number of tools accessed and tokens consumed, so you always know what data the AI used.

---

## The Multi-Agent Analysis Engine

Flowdeck's analysis is produced by the `tradingagents` package — a LangGraph-based multi-agent graph. You can run it directly in your own scripts. The engine reads all its data (quotes, filings, news) from a running Flowdeck backend. So start the backend first, and set `INFO_SERVICE_URL` to its address (for example `export INFO_SERVICE_URL=http://127.0.0.1:8002`). Without it, the engine stops at once with "INFO_SERVICE_URL ... must be set".

```python
from datetime import datetime, timezone

from ai_engine.tradingagents.graph.trading_graph import TradingAgentsGraph
from ai_engine.tradingagents.default_config import DEFAULT_CONFIG

config = DEFAULT_CONFIG.copy()
# config["deep_think_llm"] = "gpt-4o"
# config["quick_think_llm"] = "gpt-4o-mini"

# The default list leaves out "sec", so name all six analysts here
analysts = ["market", "social", "technical", "fundamentals", "sec", "valuation"]
ta = TradingAgentsGraph(selected_analysts=analysts, debug=True, config=config)
# Pass today's date: fundamentals and valuation always read today's live data
_, decision = ta.propagate("NVDA", datetime.now(timezone.utc).date().isoformat())
print(decision)
```

To run one analysis without writing code, use the ready-made script (it also saves the reports). By default it runs all six analysts; pass `--analysts` to pick a subset (it stops with an error on an unknown name). It analyses today (UTC); `--analysis-date` accepts only today or one day either side, and any other date stops with an error before anything is saved:

```bash
python backend/run_analysis_standalone.py --ticker NVDA \
  --info-service-url http://127.0.0.1:8002
```

**Analysis flow:**

1. **Specialized analysts** — Market, News & Sentiment, Fundamentals, Technical, SEC, and Valuation analysts each produce a focused report and score
2. **Bull, Bear and Neutral debate** — Three AI researchers (one optimistic, one cautious, one balanced) argue the case across multiple rounds, stress-testing the investment case
3. **Research Manager decides** — Weighs the debate, writes the investment plan, and issues the BUY / SELL / HOLD call
4. **Trader** — Turns the plan into an actionable trade stance. This is the last step; there is no separate risk debate

Configuration options: `ai_engine/tradingagents/default_config.py`

---

## Documentation

| Doc | Description |
|-----|-------------|
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Production deployment (systemd, Nginx, SSL) |
| [docs/DEPLOYMENT_UBUNTU.md](docs/DEPLOYMENT_UBUNTU.md) | Ubuntu-specific deployment guide |
| [docs/DATABASE_MIGRATION.md](docs/DATABASE_MIGRATION.md) | Running database migrations |
| [docs/STOCK_DEEP_RESEARCH.md](docs/STOCK_DEEP_RESEARCH.md) | Stock Deep Research agent (comprehensive company reports) |
| [docs/AI_ANALYSIS_FLOW.md](docs/AI_ANALYSIS_FLOW.md) | Detailed AI analysis pipeline documentation |
| [docs/BILLING_INTEGRATION_SUMMARY.md](docs/BILLING_INTEGRATION_SUMMARY.md) | Token economy and PayPal billing |

---

## License

See [LICENSE](LICENSE).
