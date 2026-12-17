# Flowdeck deployment guide

This guide covers deploying Flowdeck (backend + frontend) on a Linux server. For a detailed Ubuntu 22.04 walkthrough, see [DEPLOYMENT_UBUNTU.md](DEPLOYMENT_UBUNTU.md).

---

## Overview

| Component | Role |
|-----------|------|
| **Backend** | Python FastAPI app (port 8002). Serves API + WebSockets, runs TradingAgents analysis. |
| **Frontend** | Static React build. `scripts/deploy.sh` installs `flowdeck-frontend.service`, which serves it with `npm run preview -- --host` on port 4173 (put Nginx in front of it). |

**Requirements:** Python 3.11+ (3.11.5 or newer; 3.11 recommended), Node.js 22 LTS (22.12 or newer; for build only), 4 GB RAM minimum (8 GB for heavy analysis).

---

## 1. Prerequisites

- Linux server (Ubuntu 20.04+ or similar)
- `python3.11`, `python3.11-venv`, `git`, `curl`, `build-essential`
- Node.js 22 LTS (22.12 or newer; for building the frontend once)

---

## 2. Clone and install

```bash
cd /opt   # or your deploy path
sudo git clone https://github.com/kourgeorge/flowdeck.git
sudo chown -R $USER:$USER flowdeck
cd flowdeck
```

**Python (backend + agents):**

Recommended: `uv sync` installs the exact versions in `uv.lock` into `.venv` (this is what `scripts/deploy.sh` runs, and its systemd unit uses `.venv/bin/python`):

```bash
uv sync
source .venv/bin/activate
```

Fallback without `uv`: `requirements.txt` is generated from `uv.lock` and pins the same versions, so plain pip works too:

```bash
python3.11 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

**Environment:**

Create `backend/.env`. The backend reads only this file. A `.env` in the project root is not read by the backend.

Generate a secret for `JWT_SECRET` (at least 32 characters; the backend will not start without it):

```bash
openssl rand -hex 32
```

```env
JWT_SECRET=<output of the command above>
OPENAI_API_KEY=sk-...
CORS_ORIGINS=https://your-domain.com
FRONTEND_URL=https://your-domain.com
# Internal address the analysts use to read data. Keep it loopback when the backend
# runs on this server. Do not put your public domain here.
BACKEND_URL=http://127.0.0.1:8002
ENABLE_DAILY_SYNC=true
SYNC_SCHEDULE_TIME=06:00
```

---

## 3. Build frontend

Build the frontend to call the API on the same site. Leave `VITE_API_URL` empty (or unset). The browser then asks `https://your-domain.com/api/...`, and the nginx setup below passes those calls to the backend:

```bash
cd /opt/flowdeck/frontend
npm ci
export VITE_API_URL=
npm run build
```

Optional: to serve the API from its own host (for example `https://api.your-domain.com`), you need a separate nginx server block for that host, and you must add `https://your-domain.com` to `CORS_ORIGINS` as well as set `VITE_API_URL` to that host at build time. The rest of this guide assumes the single-host setup.

Output is in `frontend/dist/`. Nginx will serve this directory.

---

## Deploy (recommended)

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

The sections below explain the same steps by hand.

---

## 4. Run backend with systemd

Create `/etc/systemd/system/flowdeck-backend.service` (or keep `stock-dashboard-backend` for compatibility):

```ini
[Unit]
Description=Flowdeck Backend (FastAPI)
After=network.target

[Service]
Type=simple
User=www-data
Group=www-data
WorkingDirectory=/opt/flowdeck/backend

Environment=PYTHONPATH=/opt/flowdeck

Environment=FLOWDECK_ANALYSIS_WORKERS=5
Environment=FLOWDECK_ANALYSIS_QUEUE_SIZE=unlimited
# If you used the pip fallback, use /opt/flowdeck/venv/bin/python. With conda, use the conda path.
# scripts/deploy.sh is the easier way: it fills in this path for you.
ExecStart=/opt/flowdeck/.venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8002 --workers 1 --log-config /opt/flowdeck/backend/uvicorn_logging.json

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

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable flowdeck-backend
sudo systemctl start flowdeck-backend
sudo systemctl status flowdeck-backend
```

For the home-directory deployment, [scripts/flowdeck-backend.service](../scripts/flowdeck-backend.service)
is a starting template. Adjust its paths and user before installing it. In particular,
for conda deployments, activate that environment and use
`python -c 'import sys; print(sys.executable)'` to obtain the correct `ExecStart` Python
path; the template's `.venv/bin/python` must be replaced. Stop the old backend before
starting the service so both launchers do not compete for port 8002. Once systemd owns
the backend, use `systemctl restart flowdeck-backend` instead of `start_flowdeck.sh`,
which starts both frontend and backend. Read service logs with
`journalctl -u flowdeck-backend`; journald preserves them across restarts.

**Real visitor IP (contact form limit, sign-up limit and login lock):** `/api/contact` limits each visitor IP
to 5 messages per 10 minutes, `POST /api/auth/register` allows 3 new accounts per IP per
hour, and `POST /api/auth/login` locks after 30 wrong passwords
from one IP in 15 minutes. uvicorn trusts `X-Forwarded-For` only from
`--forwarded-allow-ips` (default `127.0.0.1`), which is right for the unit above:
Nginx on the same host connects from `127.0.0.1`. Keep `--host 127.0.0.1` and do not
add `--no-proxy-headers`. The template in `scripts/` binds to `0.0.0.0` for a proxy on
another machine (Caddy on a gateway); in that case also add
`--forwarded-allow-ips <proxy IP>` and open port 8002 only to that IP, as in
[DEPLOYMENT_UBUNTU.md](DEPLOYMENT_UBUNTU.md#backend-service). Without that, all
visitors share one IP, so 30 wrong passwords from anyone would lock logins for
everyone for 15 minutes, and after 3 sign-ups nobody else could create an account for an hour.

**Analysis capacity:** Use one Uvicorn worker with
`FLOWDECK_ANALYSIS_WORKERS=5` (the default) to run up to five ticker analyses
concurrently. This limits expensive ticker analyses across normal
requests, Mission Control, and scheduled jobs within the process. Additional jobs
wait with status `queued`, with no default queue-length cap
(`FLOWDECK_ANALYSIS_QUEUE_SIZE=unlimited`). Graph construction, LLM clients, and data
fetching begin only when a worker is available. To optionally cap the waiting
queue, set `FLOWDECK_ANALYSIS_QUEUE_SIZE` to a nonnegative integer; 0 allows only
active jobs. If a configured cap is exhausted, the start endpoint returns HTTP 503 with
`Retry-After: 60`; Mission Control reports the rejected tickers in `failed`.
Rejected charged runs are refunded. Completed and failed runs release their
in-memory state. Measure peak RAM and swap before raising concurrency.

Waiting jobs retain lightweight metadata in memory; their parameters and admission
are also persisted in SQLite. Graceful shutdown cancels waiting jobs and refunds
their charges. On restart, recovery marks interrupted queued/running executions
failed, refunds actual charges once, and releases unfinished chat reservations.
It does not automatically rerun paid work. Terminal status comes from SQLite.

One backend process/replica is required. A database-adjacent process lock rejects
additional workers before recovery starts. Kubernetes uses one backend replica
with `Recreate`; do not attach a backend HPA. Multiple API processes require a
shared durable worker/ownership design, not just a larger Uvicorn worker count.

**Upgrade from pre-October 2026 versions:** Follow the backup, data-path migration,
credential rotation, and payment checks in
[Critical/high remediation](CRITICAL_HIGH_REMEDIATION.md#deployment-notes).
The container database, cache, and generated results now live under `/app/data`.
Existing login tokens are invalidated and legacy API keys must be recreated.

**Permissions:** Ensure the service user can read `backend/.env` (it holds `JWT_SECRET`) and write to `results/` (only needed if you turn on `WRITE_AI_REPORTS_TO_RESULTS`):

```bash
sudo chown -R www-data:www-data /opt/flowdeck/results /opt/flowdeck/backend
sudo chown www-data:www-data /opt/flowdeck/backend/.env
sudo chmod 640 /opt/flowdeck/backend/.env
```

---

## 5. Nginx (reverse proxy + static frontend)

Install Nginx, then create a site config (e.g. `/etc/nginx/sites-available/flowdeck`):

```nginx
upstream flowdeck_backend {
    server 127.0.0.1:8002;
}

server {
    listen 80;
    server_name your-domain.com www.your-domain.com;

    root /opt/flowdeck/frontend/dist;
    index index.html;
    location / {
        try_files $uri $uri/ /index.html;
    }

    # Contact form: messages are small, so refuse big bodies before they reach the backend.
    location = /api/contact {
        client_max_body_size 16k;
        proxy_pass http://flowdeck_backend;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # Regex-anchored so it matches only /api and /api/*,
    # not the frontend's /api-docs route (a prefix match on "/api" would swallow it).
    location ~ ^/api(/|$) {
        proxy_pass http://flowdeck_backend;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location /ws {
        proxy_pass http://flowdeck_backend;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
    }
    # Answered by nginx itself. The backend's /health is not public.
    location /health {
        access_log off;
        return 200 "healthy\n";
        add_header Content-Type text/plain;
    }
}
```

Enable and reload:

```bash
sudo ln -s /etc/nginx/sites-available/flowdeck /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

---

## 6. SSL (recommended)

Using Let’s Encrypt with Nginx:

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d your-domain.com -d www.your-domain.com
```

Certbot will adjust the Nginx config for HTTPS and renewal.

---

## 7. Environment variables reference

| Variable | Where | Description |
|----------|--------|-------------|
| `JWT_SECRET` | Backend `.env` | **Required.** At least 32 characters (`openssl rand -hex 32`). The backend refuses to start without it. |
| `OPENAI_API_KEY` | Backend `.env` | Required for agents |
| `ALPHA_VANTAGE_API_KEY` | Backend `.env` | Optional. Backup source for price history and technical indicators when Yahoo fails. Leave it unset unless you have a real key: any value turns the backup on. |
| `CORS_ORIGINS` | Backend `.env` | Allowed frontend origins (comma-separated) |
| `FRONTEND_URL` | Backend `.env` | **Required in production.** Public website address, e.g. `https://your-domain.com`. Used for Google login and PayPal redirects and for share and email links. Defaults to `http://localhost:3003`, which sends users to localhost. |
| `BACKEND_URL` | Backend `.env` | Internal address analyses use to read data. Keep `http://127.0.0.1:8002` when the backend is on the same server. |
| `VITE_API_URL` | Build-time | API base URL for the frontend (set before `npm run build`). Leave empty for same origin through nginx `/api`. |
| (port) | uvicorn command | The backend port comes from `--port` in the uvicorn or systemd command (we use 8002). There is no `PORT` variable. |
| `ENABLE_DAILY_SYNC` | Backend `.env` | `true` to run in-process daily sync |
| `SYNC_SCHEDULE_TIME` | Backend `.env` | e.g. `06:00` |

---

## 8. Verify

- **Backend:** `curl http://localhost:8002/health` → `{"status":"healthy",...}`
- **Site:** Open `http://your-domain.com` (or HTTPS)
- **API docs:** `https://your-domain.com/api/docs`
- **Report:** Search a ticker and trigger an analysis to confirm the full pipeline.

---

## 9. Troubleshooting

| Issue | What to check |
|-------|----------------|
| Backend won’t start | `sudo journalctl -u flowdeck-backend -f`; ensure `PYTHONPATH=/opt/flowdeck` and `tradingagents` is importable from `backend/`. |
| CORS errors | Set `CORS_ORIGINS` to the exact frontend URL(s); restart backend. |
| Reports not found | Reports are stored in the database, not in `results/`. Check that `DATABASE_URL` points at the right database. Only completed runs count as reports. |
| 502 Bad Gateway | Backend running on 8002; Nginx upstream points to `127.0.0.1:8002`. |
| Wrong API in browser | Rebuild frontend with correct `VITE_API_URL` and redeploy `frontend/dist/`. |

---

## 10. Upgrades

With the home-directory deployment, run `sudo ./scripts/deploy.sh` (see [Deploy](#deploy-recommended)); run any database migration first. By hand:

```bash
cd /opt/flowdeck
git pull origin main
uv sync && source .venv/bin/activate
# without uv: source venv/bin/activate && pip install -r requirements.txt   (pinned from uv.lock)
python backend/scripts/migrate_token_economy.py   # if token economy / new DB schema was added
cd frontend && npm ci && npm run build   # set VITE_API_URL if needed
sudo systemctl restart flowdeck-backend
```

**Database migrations:** If the upgrade adds new tables or columns, run the migration script before restarting. See [DATABASE_MIGRATION.md](DATABASE_MIGRATION.md) for details.

---

## Optional: daily sync via cron

Instead of (or in addition to) in-process sync, you can call the sync endpoint daily. The endpoint is admin-only, so set `FLOWDECK_ADMIN_API_KEY` to an admin user's API key (`fd_live_...`, see [API_KEY_AUTHENTICATION.md](API_KEY_AUTHENTICATION.md)) at the top of the crontab; without it every call gets a 401:

```cron
FLOWDECK_ADMIN_API_KEY=fd_live_...
0 6 * * * curl -s -X POST http://127.0.0.1:8002/api/sync/major-stocks -H "Authorization: Bearer $FLOWDECK_ADMIN_API_KEY" -H "Content-Type: application/json" -d '{}'
```

Or use the script (set `BACKEND_URL` if needed; it exits with an error if `FLOWDECK_ADMIN_API_KEY` is missing):

```cron
FLOWDECK_ADMIN_API_KEY=fd_live_...
0 6 * * * BACKEND_URL=http://127.0.0.1:8002 /opt/flowdeck/scripts/sync_major_stocks_daily.sh
```

---

For step-by-step Ubuntu 22.04 instructions (Python/Node install, firewall, full Nginx example), see **[DEPLOYMENT_UBUNTU.md](DEPLOYMENT_UBUNTU.md)**.
