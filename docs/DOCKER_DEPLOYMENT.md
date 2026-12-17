# Docker Deployment Guide for Flowdeck

This guide covers deploying Flowdeck using Docker and Docker Compose for local development, testing, and production environments.

## Table of Contents

1. [Quick Start](#quick-start)
2. [Docker Compose Deployment](#docker-compose-deployment)
3. [Manual Docker Deployment](#manual-docker-deployment)
4. [Production Considerations](#production-considerations)
5. [Environment Configuration](#environment-configuration)
6. [Troubleshooting](#troubleshooting)

---

## Quick Start

### Prerequisites

- Docker 20.10+ installed
- Docker Compose 2.0+ installed
- At least 4GB RAM available
- 10GB free disk space

### 1. Clone and Configure

```bash
# Clone the repository
git clone <your-repo-url>
cd flowdeck

# Copy environment file. It must go in docker/, next to compose.yml:
# Compose does not read a .env at the repo root.
cp .env.example docker/.env

# Edit docker/.env with your API keys
nano docker/.env  # or use your preferred editor
```

Only the variables listed in the backend's `environment:` section of
`docker/compose.yml` reach the containers; anything else in `docker/.env` is ignored.

### 2. Start Services

```bash
# Build and start all services
docker compose -f docker/compose.yml up -d

# View logs
docker compose -f docker/compose.yml logs -f

# Check status
docker compose -f docker/compose.yml ps
```

### 3. Access Application

- **Frontend**: http://localhost:3000
- **Backend API**: http://localhost:3000/api (through nginx; port 8002 is not published)
- **API Docs**: http://localhost:3000/api/docs

### 4. Stop Services

```bash
# Stop services
docker compose -f docker/compose.yml down

# Stop and remove volumes (WARNING: deletes data)
docker compose -f docker/compose.yml down -v
```

---

## Docker Compose Deployment

### Architecture

The `docker/compose.yml` file defines two services:

1. **backend**: FastAPI application (port 8002, inside the Docker network only)
2. **frontend**: React app with Nginx (port 80, published as 3000)

The backend port is deliberately not published, so the API can only be reached
through nginx. Nginx has a fixed address (`172.28.0.10`) on the compose network,
and the backend is started with `FORWARDED_ALLOW_IPS=172.28.0.10`, so it trusts
`X-Forwarded-For` only from nginx and rate limits (such as the contact form)
see each visitor's real IP. Never set `FORWARDED_ALLOW_IPS` to `*`: anyone
who can reach the backend could then fake their IP. If you change the subnet in
`compose.yml`, change both values together.

### Configuration

Edit `docker/compose.yml` to customize:

```yaml
services:
  backend:
    environment:
      - ENABLE_DAILY_SYNC=true  # Enable scheduled analysis
      - ENABLE_DIGEST_SCHEDULER=true  # Enable email digests
```

### Volume Management

Data is persisted in:
- `./data`: Database and application data
- `./logs`: Application logs

```bash
# Backup data
tar -czf flowdeck-backup-$(date +%Y%m%d).tar.gz data/

# Restore data
tar -xzf flowdeck-backup-20260324.tar.gz
```

### Scaling Services

The backend must run as one container. It takes a lock on its database, so a
second backend would refuse to start. Do not scale the backend service.

To run more analyses at the same time, raise `FLOWDECK_ANALYSIS_WORKERS`
instead (default 5). You can also cap waiting analyses with
`FLOWDECK_ANALYSIS_QUEUE_SIZE` (a whole number, or `unlimited`, the default).
Set both in `docker/.env`, then restart with
`docker compose -f docker/compose.yml up -d`.

The background jobs can be turned on or off the same way, in `docker/.env`:
`ENABLE_DAILY_SYNC` (default `false` in Docker), `ENABLE_MARKET_OVERVIEW_CACHE_REFRESH`
(default `true`), `ENABLE_DIGEST_SCHEDULER` (default `false`),
`ENABLE_EVENT_MONITOR` (default `true`) and `ENABLE_WATCHLIST_UPDATES`
(default `true`). See "Analysis capacity" in [DEPLOYMENT.md](DEPLOYMENT.md).

---

## Manual Docker Deployment

### Build Images

```bash
# Build backend
docker build -t flowdeck-backend:latest -f docker/backend.Dockerfile .

# Build frontend
docker build -t flowdeck-frontend:latest -f docker/frontend.Dockerfile .
```

### Run Backend

```bash
docker run -d \
  --name flowdeck-backend \
  -p 8002:8002 \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/logs:/app/logs \
  -e OPENAI_API_KEY=your-key \
  -e JWT_SECRET=your-secret \
  --restart unless-stopped \
  flowdeck-backend:latest
```

### Run Frontend

```bash
docker run -d \
  --name flowdeck-frontend \
  -p 80:80 \
  --link flowdeck-backend:backend \
  --restart unless-stopped \
  flowdeck-frontend:latest
```

---

## Production Considerations

### 1. Database

SQLite is the only supported database. FlowDeck has no PostgreSQL driver, and its schema upgrade code works with SQLite only. Run one backend process (see [DEPLOYMENT.md](DEPLOYMENT.md)), and keep the database file on a volume so it survives restarts.

### 2. Enable HTTPS

Use a reverse proxy like Nginx or Traefik:

```yaml
services:
  nginx:
    image: nginx:alpine
    ports:
      - "443:443"
      - "80:80"
    volumes:
      - ./docker/nginx.conf:/etc/nginx/conf.d/default.conf
      - ./ssl:/etc/nginx/ssl
    depends_on:
      - frontend
      - backend
```

### 3. Set Resource Limits

```yaml
services:
  backend:
    deploy:
      resources:
        limits:
          cpus: '2'
          memory: 4G
        reservations:
          cpus: '1'
          memory: 2G
```

### 4. Health Checks

Already configured in `docker/compose.yml`:

```yaml
healthcheck:
  test: ["CMD", "curl", "-f", "http://localhost:8002/health"]
  interval: 30s
  timeout: 10s
  retries: 3
  start_period: 40s
```

### 5. Logging Configuration

```yaml
services:
  backend:
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
```

### 6. Security Best Practices

```bash
# Use secrets for sensitive data
echo "your-secret-key" | docker secret create jwt_secret -

# Run as non-root user (add to Dockerfile)
USER 1000:1000

# Scan images for vulnerabilities
docker scan flowdeck-backend:latest
```

---

## Environment Configuration

### Required Variables

```bash
# Minimum required for basic operation
# LLM settings. If LLM_PROVIDER is unset (or empty) the backend uses azure when
# both AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT are set, else openai.
LLM_PROVIDER=azure  # or openai, or leave unset
AZURE_OPENAI_API_KEY=...
AZURE_OPENAI_ENDPOINT=https://your-resource.openai.azure.com
DEEP_THINK_MODEL=...
QUICK_THINK_MODEL=...
# OPENAI_API_KEY=sk-...  # only if LLM_PROVIDER=openai
JWT_SECRET=...  # Generate with: openssl rand -hex 32

# Required in production: the public address of your website.
# Used for Google login and PayPal redirects and for share and email links.
# If unset, Docker uses http://localhost:3000, so users land on localhost.
# (A backend run outside Docker falls back to http://localhost:3003.)
FRONTEND_URL=https://your-domain
```

### Optional Features

```bash
# Alpha Vantage: optional backup for prices and indicators.
# Leave unset unless you have a real key (any value turns the fallback on).
ALPHA_VANTAGE_API_KEY=...

# Google OAuth
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
GOOGLE_REDIRECT_URI=http://localhost:3000/api/auth/google/callback

# PayPal Payments
PAYPAL_CLIENT_ID=...
PAYPAL_CLIENT_SECRET=...
PAYPAL_MODE=sandbox  # or 'live'

# Share links (a Fernet key; leave empty to turn sharing off)
SHARE_SECRET_KEY=...  # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# Email Notifications (sent through AgentMail)
AGENTMAIL_API_KEY=am_...
AGENTMAIL_INBOX_ID=your-inbox@agentmail.to
AGENTMAIL_SMTP_USER=your-inbox@agentmail.to
AGENTMAIL_SMTP_HOST=smtp.agentmail.to
AGENTMAIL_SMTP_PORT=465
AGENTMAIL_SMTP_PASSWORD=...  # optional; overrides the API key for SMTP login
```

Email uses the `AGENTMAIL_*` names only. The backend does not read `SMTP_*`.
Email needs `AGENTMAIL_INBOX_ID` plus `AGENTMAIL_API_KEY` or
`AGENTMAIL_SMTP_PASSWORD`; without either key, emails are silently skipped.
Make sure these
variables are passed into the container (for example with `--env-file` or in
the `environment:` list of `docker/compose.yml`). A value in `docker/.env`
does not reach the container on its own.

---

## Troubleshooting

### Container Won't Start

```bash
# Check logs
docker compose -f docker/compose.yml logs backend
docker compose -f docker/compose.yml logs frontend

# Check container status
docker compose -f docker/compose.yml ps

# Inspect container
docker inspect flowdeck-backend
```

### Port Already in Use

```bash
# Find process using port 3000
lsof -i :3000  # macOS/Linux
netstat -ano | findstr :3000  # Windows

# Change port in docker/compose.yml
ports:
  - "3001:80"  # Use 3001 externally (frontend service)
```

### Database Issues

```bash
# Access database
docker compose -f docker/compose.yml exec backend sqlite3 /app/data/flowdeck.db

# Reset database (WARNING: deletes all data)
docker compose -f docker/compose.yml down -v
rm -rf data/flowdeck.db
docker compose -f docker/compose.yml up -d
```

### Memory Issues

```bash
# Check resource usage
docker stats

# Increase Docker memory limit (Docker Desktop)
# Settings → Resources → Memory → Increase to 8GB

# Or set limits in docker/compose.yml
deploy:
  resources:
    limits:
      memory: 4G
```

### Network Issues

```bash
# Check network
docker network ls
docker network inspect flowdeck-network

# Recreate network
docker compose -f docker/compose.yml down
docker network prune
docker compose -f docker/compose.yml up -d
```

### Image Build Fails

```bash
# Clear build cache
docker builder prune -a

# Build with no cache
docker compose -f docker/compose.yml build --no-cache

# Check disk space
docker system df
docker system prune -a  # Clean up unused data
```

### Frontend Can't Connect to Backend

1. Check backend is running: `docker compose -f docker/compose.yml ps`
2. Check backend health: `docker compose -f docker/compose.yml exec backend curl -f http://localhost:8002/health`
3. Verify `docker/nginx.conf` has the correct backend URL
4. Check browser console for CORS errors
5. Verify CORS_ORIGINS includes frontend URL

### Performance Issues

```bash
# Monitor resources
docker stats

# Check logs for errors
docker compose -f docker/compose.yml logs --tail=100 backend

# Increase resources in docker/compose.yml
resources:
  limits:
    cpus: '4'
    memory: 8G
```

---

## Useful Commands

```bash
# View logs
docker compose -f docker/compose.yml logs -f [service]

# Execute command in container
docker compose -f docker/compose.yml exec backend bash
docker compose -f docker/compose.yml exec backend python -c "print('Hello')"

# Restart specific service
docker compose -f docker/compose.yml restart backend

# Update images
docker compose -f docker/compose.yml pull
docker compose -f docker/compose.yml up -d

# Clean up
docker compose -f docker/compose.yml down --rmi all --volumes --remove-orphans

# Export/Import images
docker save flowdeck-backend:latest | gzip > flowdeck-backend.tar.gz
docker load < flowdeck-backend.tar.gz
```

---

## Next Steps

- For IBM Cloud deployment, see [IBM_CLOUD_DEPLOYMENT.md](./IBM_CLOUD_DEPLOYMENT.md)
- For production deployment on VPS, see [DEPLOYMENT.md](./DEPLOYMENT.md)
- For development setup, see [README.md](../README.md)

---

## Support

For Docker-specific issues:
- Docker Documentation: https://docs.docker.com/
- Docker Compose Documentation: https://docs.docker.com/compose/

For Flowdeck application issues:
- Check application logs
- Review environment configuration
- Open an issue on GitHub
