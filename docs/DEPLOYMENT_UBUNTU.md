# Deployment Guidelines for Ubuntu

This guide covers deploying the TradingAgents framework and Stock Dashboard on Ubuntu 22.04 LTS (or 20.04+) in **production**.

---

## Production Configuration Checklist

Before deploying, set these values. Replace `your-domain.com` with your actual domain.

| Variable | Where | Production Value | Notes |
|----------|-------|------------------|-------|
| `CORS_ORIGINS` | `backend/.env` | `https://your-domain.com,https://www.your-domain.com` | **Required.** Comma-separated frontend URLs. Do not rely on localhost defaults. |
| `FRONTEND_URL` | `backend/.env` | `https://your-domain.com` | **Required in production.** The public address of your website. The backend uses it to send users back to the site after Google login and PayPal, and in share and email links. If unset it falls back to `http://localhost:3003`, so users land on localhost. |
| `VITE_API_URL` | Before `npm run build` | `https://your-domain.com` or `''` | If API is at `/api` on same domain, use `''` for same-origin. If API is on `api.your-domain.com`, use full URL. |
| `BACKEND_URL` | `backend/.env` | `http://127.0.0.1:8002` | Used internally by analysis service and cron on same server. Keep as loopback. |
| `INFO_SERVICE_URL` | `backend/.env` (optional) | Same as `BACKEND_URL` | Override only if backend is on another host. |
| `ENABLE_DAILY_SYNC` | `backend/.env` | `true` | Enable in-process daily sync. |
| `SYNC_SCHEDULE_TIME` | `backend/.env` | `06:00` | Time for daily sync. |
| (port) | uvicorn or systemd command | `8002` | Backend port (Caddy on gateway proxies to it). Set with `--port`; there is no `PORT` variable. |

**Important:** Caddy runs on the gateway machine; the Flowdeck server runs the backend (8002) and frontend (4173). Cron and in-process agents call the backend via loopback.

**Config files:** No code changes are required. `backend/config.py` reads `CORS_ORIGINS` and `BACKEND_URL` from the environment, and the backend also reads `FRONTEND_URL`; set all three in `backend/.env`.

---

## Overview

The system has two main components:

1. **TradingAgents** — Python-based multi-agent trading framework (CLI, backend services)
2. **Stock Dashboard** — FastAPI backend + React frontend

---

## Prerequisites

### System Requirements

- Ubuntu 22.04 LTS (or 20.04+)
- 2+ CPU cores, 4 GB RAM minimum (8 GB recommended for AI analysis)
- Internet access for API calls (OpenAI, Alpha Vantage, yfinance, SEC EDGAR)
- Optional: Domain name and SSL for production

### Install System Dependencies

```bash
sudo apt update
sudo apt install -y build-essential git curl wget python3-dev
```

---

## 1. Install Python 3.11

```bash
sudo apt install -y python3.11 python3.11-venv python3.11-dev python3-pip
python3.11 --version  # Should show 3.11.x
```

### Optional: Use pyenv for flexible Python versions

```bash
curl https://pyenv.run | bash
# Add to ~/.bashrc or ~/.zshrc:
#   export PATH="$HOME/.pyenv/bin:$PATH"
#   eval "$(pyenv init -)"
exec "$SHELL"
pyenv install 3.11
pyenv global 3.11
```

### Optional: Use Miniconda

```bash
# Download and install Miniconda (Linux x86_64)
wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh
bash Miniconda3-latest-Linux-x86_64.sh -b -p $HOME/miniconda3
rm Miniconda3-latest-Linux-x86_64.sh

# Add to PATH (add to ~/.bashrc for persistence)
export PATH="$HOME/miniconda3/bin:$PATH"

# Create environment with Python 3.11
conda create -n flowdeck python=3.11 -y
conda activate flowdeck
```

When using Miniconda, replace `source .venv/bin/activate` with `conda activate flowdeck` in the steps below. For systemd, use the conda Python path (e.g. `$HOME/miniconda3/envs/flowdeck/bin/python`).

---

## 2. Install Node.js (for frontend build)

```bash
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt install -y nodejs
node --version   # Should show v22.12 or newer
npm --version
```

---

## 3. Clone and Setup Repository

```bash
cd /opt  # or your preferred deploy path
sudo git clone https://github.com/kourgeorge/flowdeck.git
sudo chown -R $USER:$USER flowdeck
cd flowdeck
```

---

## 4. Backend Setup (Stock Dashboard)

### Create virtual environment

**Option A: uv (default)**

`uv sync` (in the next step) creates `.venv` for you, so just go to the project folder:

```bash
cd /opt/flowdeck
```

Without uv, create a venv yourself and activate it (this is the pip fallback, and it uses `venv`, not `.venv`):

```bash
python3.11 -m venv venv
source venv/bin/activate
```

**Option B: Miniconda** (if you used Miniconda in section 1)

```bash
cd /opt/flowdeck
conda activate flowdeck
# Skip creating venv; use conda env for packages
```

### Install Python dependencies

All backend, TradingAgents, and EDGAR dependencies are in the repo root. Recommended: `uv sync`, which installs the exact versions in `uv.lock` into `.venv` (this is what `scripts/deploy.sh` runs):

```bash
uv sync
source .venv/bin/activate
```

Fallback without `uv` (inside the venv or conda env above): `requirements.txt` is generated from `uv.lock` and pins the same versions, so plain pip works too:

```bash
pip install --upgrade pip
pip install -r requirements.txt
```

There is no separate `backend/requirements.txt`; use the root `requirements.txt` only.

### Environment variables

Create `backend/.env`. The backend loads only this file, so put everything here: `JWT_SECRET`, the API keys, and the production settings (see Production Configuration Checklist).

```bash
cp backend/.env.example backend/.env
openssl rand -hex 32   # use the output as JWT_SECRET
nano backend/.env
```

`JWT_SECRET` is required and must be at least 32 characters. The backend will not start without it. Do not create a root `.env` for the backend; it is not read.

```env
# Production: required for CORS (do not rely on localhost defaults)
CORS_ORIGINS=https://your-domain.com,https://www.your-domain.com

# Production: required. Public site address used for login, PayPal, share and email links
FRONTEND_URL=https://your-domain.com

# Internal: analysis service and cron call backend via loopback on same server
BACKEND_URL=http://127.0.0.1:8002

# Daily sync
ENABLE_DAILY_SYNC=true
SYNC_SCHEDULE_TIME=06:00
```

Replace `your-domain.com` with your actual domain. If your API is on a subdomain (e.g. `api.your-domain.com`), add it to `CORS_ORIGINS` as well.

---

## 5. Frontend Build (Stock Dashboard)

```bash
cd /opt/flowdeck/frontend
cp .env.example .env   # optional; edit for production
npm ci
npm run build
```

For production, set the API URL before build (in `.env` or inline). If the API is served at `/api` on the same domain as the frontend, use same-origin:

```bash
# Same-origin (API at https://your-domain.com/api): leave empty
export VITE_API_URL=
npm run build
```

If the API is on a separate subdomain:

```bash
export VITE_API_URL=https://api.your-domain.com
npm run build
```

Built assets will be in `frontend/dist/`.

---

## 5.4. Prerendering for AI Crawlers

`npm run build` runs the normal Vite build, then automatically a prerender pass (`npm run prerender`) that renders the fully-static pages (`/architecture`, `/contact`, `/how-it-works`, `/privacy`, `/terms`, `/tps`) to real HTML via `react-dom/server` — no headless browser — and writes them into `frontend/dist/` as `<route>.html` (e.g. `dist/tps.html`).

This exists because these routes only ever render an empty `<div id="root"></div>` until client JS runs, which AI crawlers (ChatGPT, Perplexity, Claude, etc.) generally don't execute — they'd otherwise see no content at all. `vite preview`'s built-in fallback already checks for `<path>.html` before falling back to the SPA shell, so this needs no extra web-server configuration on this deployment path. If you deploy via `docker/frontend.Dockerfile` + `docker/nginx.conf` instead, nginx's `try_files` is configured to prefer the prerendered file too.

The prerender step is a safety-first, all-or-nothing pass: every route is rendered and checked (minimum text length, no leftover loading spinner, no error-page text, `<main>` present, expected JSON-LD present) in memory before anything is written. If any route fails its checks, `npm run build` exits non-zero — but `frontend/dist/` itself is left exactly as the plain Vite build produced it, so the site you already have is still fully deployable; you just won't get prerendered pages for crawlers until the failure is fixed. To see the acceptance-gate measurements without writing anything, run `PRERENDER_REPORT=1 npm run prerender` against an existing `dist/`.

Only those 6 routes are prerendered; every other route (`/dashboard`, `/market`, `/tickers/*`, etc.) is untouched and still served as the normal client-rendered SPA.

---

## 5.5. Serve Frontend with npm preview

Caddy on the gateway proxies traffic to this server.

### Run preview (accepts connections from outside)

```bash
cd /opt/flowdeck/frontend
npm run preview -- --host
```

- Listens on **port 4173** by default (or another port if 4173 is in use)
- `--host` makes it listen on all interfaces (0.0.0.0) so the gateway can reach it
- `vite.config.ts` includes `allowedHosts: true` so any Host header (e.g. `flowdeck.kour.me`) is accepted

### systemd service for production

Create `/etc/systemd/system/flowdeck-frontend.service`:

```ini
[Unit]
Description=Stock Dashboard Frontend (Vite preview)
After=network.target

[Service]
Type=simple
User=george
Group=george
WorkingDirectory=/opt/flowdeck/frontend

ExecStart=/usr/bin/npm run preview -- --host

Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Adjust `User`/`Group` to your deploy user. Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable flowdeck-frontend
sudo systemctl start flowdeck-frontend
```

### Caddy on gateway

Configure Caddy on the gateway to proxy `/api` and `/ws` to the backend, everything else to the frontend preview, and redirect `www` and any legacy domain to the canonical `flowdeck.biz` host:

```caddy
www.flowdeck.biz {
    redir https://flowdeck.biz{uri} permanent
}

flowdeck.biz {
    # The contact form needs only a few KB; refuse bigger bodies at the edge.
    @contact path /api/contact
    request_body @contact {
        max_size 16KB
    }

    @api path /api /api/* /ws /ws/*
    handle @api {
        reverse_proxy 192.168.1.110:8002
    }
    handle {
        reverse_proxy 192.168.1.110:4173
    }

    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "strict-origin-when-cross-origin"
        Permissions-Policy "geolocation=(), camera=(), microphone=()"
    }
}
```

Replace `192.168.1.110` with your Flowdeck server IP. `reverse_proxy` sends the visitor's IP in `X-Forwarded-For` by default, and it replaces any `X-Forwarded-For` the visitor sent. Do not add `trusted_proxies` here: nothing sits in front of Caddy, so that would let visitors choose their own IP. Open port **4173** on the Flowdeck server firewall (or your gateway must reach it on the LAN). Without the `www` redirect, both hosts serve identical content with no canonical relationship between them, which splits search/AI-crawler trust signals across two domains instead of one.

---

## 5.6. Optional: Run Backend Manually

To run the backend directly (e.g. for testing before systemd):

```bash
cd /opt/flowdeck
source .venv/bin/activate   # or: conda activate flowdeck
cd backend
python run.py
```

Or with uvicorn directly:

```bash
cd /opt/flowdeck
source .venv/bin/activate
cd backend
uvicorn main:app --host 127.0.0.1 --port 8002 --log-config uvicorn_logging.json
```

The `--log-config` option loads a filter that hides login tokens from the access log. Without it, the 7-day WebSocket tokens end up in the logs.

For production, use `--host 127.0.0.1` so only localhost can reach it. For development with auto-reload, run `python -m uvicorn main:app --host 127.0.0.1 --port 8002 --reload --log-config uvicorn_logging.json` (`python run.py` does not reload).

Verify: `curl http://127.0.0.1:8002/health`

---

## 6. Run with systemd (Production)

### Deploy (recommended)

On the server, from the repo folder, run this the first time **and after every change** made in development:

```bash
cd ~/repositories/flowdeck
sudo ./scripts/deploy.sh
```

It does, in order:

1. `git pull --ff-only` as your user. It stops if tracked files have uncommitted changes (it never stashes or resets them). Use `--no-pull` to deploy what is already checked out.
2. `uv sync`, then `npm ci` and `npm run build` in `frontend/`. If any of these fails, the script stops and the running site is left as it was.
3. Writes `flowdeck-backend.service` (uvicorn, port 8002) and `flowdeck-frontend.service` (`npm run preview -- --host`, port 4173) to `/etc/systemd/system/`, filled in from the templates in `scripts/` with your user, the repo path, `.venv/bin/python` and the `npm` it finds for your user (nvm works). The first time it also runs `scripts/stop_flowdeck.sh` so old hand-started processes free the ports.
4. `systemctl daemon-reload`, `enable` and `restart` both services, then checks that ports 8002 and 4173 answer. It exits with an error and the `journalctl` command to run if one does not.

The project needs Python 3.11.5 or newer (`.python-version` says `3.11`). If an older `.venv` was built on Python 3.10, the `uv sync` in step 2 deletes it and builds a new one on Python 3.11 by itself (uv downloads 3.11 if it is missing), so the first deploy after the move to 3.11 takes a few minutes longer. Nothing needs to be deleted by hand.

Both services are enabled, so they start by themselves when the machine boots, and systemd restarts them if they stop (`Restart=always`). The script is safe to run again and again.

- See what it would do without changing anything (no root needed): `./scripts/deploy.sh --dry-run`
- Run the services as another account: `sudo ./scripts/deploy.sh --user NAME`
- Logs: `journalctl -u flowdeck-backend -f` and `journalctl -u flowdeck-frontend -f`

**Check that boot start works:**

```bash
systemctl is-enabled flowdeck-backend flowdeck-frontend   # both print "enabled"
sudo reboot
# after the machine is back up:
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8002/health
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:4173/
```

Both should print `200`. `scripts/start_flowdeck.sh` is now only for local development; do not use it on the server, or it will fight the services over the ports.

To change a unit setting (for example `FORWARDED_ALLOW_IPS`), edit the template in `scripts/`, commit it, and run `deploy.sh` again; edits made directly in `/etc/systemd/system/` are overwritten on the next deploy.

The rest of this section shows how to set the services up by hand (older guides call them `flowdeck-*`; `deploy.sh` uses `flowdeck-backend` and `flowdeck-frontend`).

### Backend service

Create `/etc/systemd/system/flowdeck-backend.service`:

```ini
[Unit]
Description=Stock Dashboard Backend (FastAPI)
After=network.target

[Service]
Type=simple
User=www-data
Group=www-data
WorkingDirectory=/opt/flowdeck/backend

# Python path for tradingagents package
Environment=PYTHONPATH=/opt/flowdeck

# Listen on all interfaces: Caddy on the gateway connects over the LAN, and
# cron / BACKEND_URL connect over 127.0.0.1. Trust X-Forwarded-For only from
# the gateway; replace 192.168.1.1 with your gateway's LAN IP.
# If you used the pip fallback, use /opt/flowdeck/venv/bin/python. With conda, use the conda path.
# scripts/deploy.sh is the easier way: it fills in this path for you.
ExecStart=/opt/flowdeck/.venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8002 --forwarded-allow-ips 192.168.1.1 --log-config /opt/flowdeck/backend/uvicorn_logging.json

Restart=always
RestartSec=5
TimeoutStopSec=30
KillMode=control-group
# Safety net (T-485): the default 1024 open-file limit was once hit, and then the database could not be opened.
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
```

The `--log-config` option loads a filter that hides login tokens from uvicorn's access log. Without it, the 7-day WebSocket tokens are written to the logs.

**Important:** Binding to `0.0.0.0` is required so Caddy on the gateway can proxy requests. Because that also opens port 8002 to the LAN, limit it to the gateway with the firewall (section 9). Adjust `User`/`Group` and paths to match your setup. Ensure the user has read access to `results/` and `backend/.env`. The app loads `backend/.env` itself, so the unit needs no `EnvironmentFile=` line.

**Miniconda users:** Replace `ExecStart` with your conda Python path, e.g. `/home/YOUR_USER/miniconda3/envs/flowdeck/bin/python`. Ensure `User` matches the account where Miniconda is installed.

**The contact form limit, the sign-up limit and the login lock need the real visitor IP.** `/api/contact` allows 5 messages per IP every 10 minutes, `POST /api/auth/register` allows 3 new accounts per IP per hour, and `POST /api/auth/login` locks after 30 wrong passwords from one IP in 15 minutes. All three use the IP uvicorn reports. uvicorn takes that IP from `X-Forwarded-For` only when the request comes from an address in `--forwarded-allow-ips` (default `127.0.0.1`). Caddy runs on the gateway, not on this server, so without `--forwarded-allow-ips <gateway IP>` every visitor shows up as the gateway and they all share one limit of 5. Worse, they share one login lock: 30 wrong passwords from anyone would lock logins for everyone for 15 minutes, and after 3 sign-ups from anyone nobody else could create an account for an hour. Keep these in place:

- `--forwarded-allow-ips` is the gateway's IP only. Never use `*`: anyone who can reach port 8002 could then pick their own IP and skip the limit.
- Do not add `--no-proxy-headers` (proxy headers are on by default).
- Port 8002 is open only to the gateway (section 9), so nobody can bypass Caddy.

If Caddy ever runs on this same server, bind with `--host 127.0.0.1` instead, drop `--forwarded-allow-ips` (the default `127.0.0.1` is then correct), point Caddy at `127.0.0.1:8002`, and close port 8002 in the firewall.

To check: send a contact message through the site and look for the visitor's public IP (not the gateway's) in the backend access log (`journalctl -u flowdeck-backend`).

### Frontend (npm preview)

The frontend is served by npm preview (section 5.5). Caddy on the gateway proxies to it.

### Enable and start services

```bash
sudo systemctl daemon-reload
sudo systemctl enable flowdeck-backend flowdeck-frontend
sudo systemctl start flowdeck-backend flowdeck-frontend
sudo systemctl status flowdeck-backend flowdeck-frontend
```

---

## 7. SSL (Caddy on gateway)

Caddy on the gateway obtains and renews Let's Encrypt certificates automatically. Ensure your domain DNS points to the gateway IP; Caddy will handle HTTPS.

---

## 8. Cron for Daily Sync (Optional)

If you prefer cron over the in-process scheduler:

```bash
crontab -e
```

Add (adjust path to your deploy directory). The sync endpoint is admin-only, so set `FLOWDECK_ADMIN_API_KEY` to an admin user's API key (`fd_live_...`, see [API_KEY_AUTHENTICATION.md](API_KEY_AUTHENTICATION.md)). The script sends it as `Authorization: Bearer ...` and exits with an error if it is missing:

```cron
FLOWDECK_ADMIN_API_KEY=fd_live_...
0 6 * * * /opt/flowdeck/scripts/sync_major_stocks_daily.sh
```

The script defaults to `BACKEND_URL=http://127.0.0.1:8002`; that is correct when cron runs on the same server as the backend. Override only if the backend is on another host.

---

## 9. Firewall (Flowdeck server)

On the Flowdeck server, allow SSH and let only the gateway reach the backend and frontend ports (replace `192.168.1.1` with your gateway's LAN IP):

```bash
sudo ufw allow 22/tcp   # SSH
sudo ufw allow from 192.168.1.1 to any port 8002 proto tcp # Backend, gateway only
sudo ufw allow from 192.168.1.1 to any port 4173 proto tcp # Frontend preview, gateway only
sudo ufw enable
```

If you earlier ran `sudo ufw allow 8002/tcp` or `sudo ufw allow 4173/tcp`, remove those rules (`sudo ufw delete allow 8002/tcp`, same for 4173); otherwise the ports stay open to everyone. Direct access to 8002 would skip Caddy's body limit and HTTPS.

Ports 80 and 443 are on the gateway machine; Caddy handles SSL there.

---

## 10. Directory Permissions

Ensure the service user can read/write where needed:

```bash
# If using www-data
sudo chown -R www-data:www-data /opt/flowdeck/results
sudo chown -R www-data:www-data /opt/flowdeck/backend
sudo chown www-data:www-data /opt/flowdeck/backend/.env
sudo chmod 640 /opt/flowdeck/backend/.env
```

---

## 11. Environment Variables Reference

| Variable | Location | Production | Description |
|----------|----------|------------|-------------|
| `JWT_SECRET` | Backend `.env` | Required | At least 32 characters (`openssl rand -hex 32`). The backend refuses to start without it. |
| `OPENAI_API_KEY` | Backend `.env` | Required | Required for agents |
| `ALPHA_VANTAGE_API_KEY` | Backend `.env` | Optional | Backup source for price history and technical indicators when Yahoo fails. Leave it unset unless you have a real key: any value turns the backup on. |
| `CORS_ORIGINS` | Backend `.env` | `https://your-domain.com,...` | **Required.** Comma-separated frontend origins. Do not use localhost. |
| `FRONTEND_URL` | Backend `.env` | `https://your-domain.com` | **Required in production.** Public website address, used for Google login and PayPal redirects and for share and email links. Defaults to `http://localhost:3003`. |
| `BACKEND_URL` | Backend `.env` | `http://127.0.0.1:8002` | Internal URL for analysis service and cron (loopback on same server) |
| `INFO_SERVICE_URL` | Backend `.env` | Same as `BACKEND_URL` | Override only if backend is on another host |
| `VITE_API_URL` | Build-time | `''` or `https://api.your-domain.com` | API base URL for frontend (see section 5) |
| `ENABLE_DAILY_SYNC` | Backend `.env` | `true` | Enable in-process daily sync |
| `SYNC_SCHEDULE_TIME` | Backend `.env` | `06:00` | Time for sync |
| (port) | uvicorn or systemd command | `8002` | Backend port (internal). Set with `--port` in the command; there is no `PORT` variable. |

---

## 12. Verify Deployment

1. **Backend health (from server):** `curl http://127.0.0.1:8002/health`
2. **Frontend:** Open `https://your-domain.com` (or `http://` before SSL) in a browser
3. **API docs:** `https://your-domain.com/api/docs` if exposed
4. **Generate report:** Search a ticker and trigger analysis to confirm end-to-end flow
5. **SEC EDGAR (optional):** For US tickers, the SEC Filings tab and SEC analyst use SEC.gov (no API key). Rate limit: 10 requests/second. Extracted sections (risk factors, MD&A) use the same LLM as analysis (OpenAI/Azure).

---

## 13. Troubleshooting

### Backend fails to start

- Check logs: `sudo journalctl -u flowdeck-backend -f`
- Verify `PYTHONPATH` includes `/opt/flowdeck`
- Ensure `tradingagents` package is importable from the backend directory

### CORS errors in browser

- Set `CORS_ORIGINS` to your production frontend URL(s), e.g. `https://your-domain.com`
- Do not rely on localhost defaults in production
- Restart the backend after changing env vars

### Reports not found

- Reports are stored in the database, not in `results/`. Check that `DATABASE_URL` in `backend/.env` points at the right database.
- Only completed runs count as reports. A run that failed or is still going will not show up.

### 502 Bad Gateway

- Confirm backend is running: `systemctl status flowdeck-backend`
- Confirm frontend is running: `systemctl status flowdeck-frontend`
- Ensure Caddy on the gateway proxies to the correct Flowdeck server IP and ports (8002, 4173)

### Prerendered pages missing or stale (`/tps`, `/architecture`, etc. show the SPA shell instead of content)

- Check for `dist/tps.html` etc. to confirm the prerender pass actually ran and wrote files.
- If the last build's prerender step failed its acceptance gates (build would have exited non-zero), `dist/` is left as a plain Vite build (see section 5.4) — re-run `PRERENDER_REPORT=1 npm run prerender` to see why, fix the page, rebuild
- Restart `flowdeck-frontend` after a rebuild — `npm run preview` serves whatever was in `dist/` when it started

---

## 14. Upgrade Procedure

Run `sudo ./scripts/deploy.sh` from the repo (section 6, Deploy); run any database migration first. By hand:

```bash
cd /opt/flowdeck
git pull origin main
uv sync && source .venv/bin/activate
# without uv: source venv/bin/activate (or: conda activate flowdeck) && pip install -r requirements.txt   (pinned from uv.lock)
python backend/scripts/migrate_token_economy.py   # run if new DB schema (e.g. token economy) was added
cd frontend && npm ci && npm run build
sudo systemctl restart flowdeck-backend flowdeck-frontend
```

**Database migrations:** When an upgrade adds new tables or columns, run the migration script before restarting the backend. Full details: [DATABASE_MIGRATION.md](DATABASE_MIGRATION.md).

---

## Summary Checklist

- [ ] Ubuntu 22.04+, Python 3.11, Node.js 22 LTS (22.12 or newer)
- [ ] Repository cloned and dependencies installed
- [ ] `backend/.env` with `JWT_SECRET` (32+ characters), API keys, and production `CORS_ORIGINS`, `FRONTEND_URL`, `BACKEND_URL`
- [ ] Frontend built with production `VITE_API_URL` (or `''` for same-origin) via `npm run build`
- [ ] systemd service for backend (bind to 0.0.0.0 when gateway is on another host, with `--forwarded-allow-ips` set to the gateway IP)
- [ ] Caddy on gateway configured (see section 5.5)
- [ ] npm preview and backend systemd services running
- [ ] Caddy on gateway handles SSL automatically
- [ ] Firewall on Flowdeck server: 22 open; 8002 and 4173 open only to the gateway
- [ ] Permissions on `results/` and `backend/.env` (the service user must be able to read it)
- [ ] Cron or in-process daily sync (optional)
