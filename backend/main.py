"""FastAPI application for ticker dashboard backend."""

import asyncio
import logging
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from scalar_fastapi import get_scalar_api_reference
from sqlalchemy import text

# Ensure backend loggers have sensible defaults (uvicorn configures root; our loggers propagate)
logging.getLogger("services.analysis_service").setLevel(logging.INFO)
logging.getLogger("services.report_service").setLevel(logging.INFO)
logger = logging.getLogger(__name__)

env_path = Path(__file__).parent / ".env"
load_dotenv(dotenv_path=env_path)

# Before anything that touches yfinance: swaps its per-thread SQLite caches for
# in-memory ones so the process stops leaking file handles (T-485).
import yfinance_setup  # noqa: F401
import app_services
import database
from config import CORS_ORIGINS
from database import init_db
from routers.analyses import run_sync_major_tickers_background, router as analyses_router, ws_router as analyses_ws_router
from routers.data_api import router as data_router
from routers.users import router as users_router
from routers.subscriptions import router as subscriptions_router
from routers.admin import router as admin_router
from routers.contact import router as contact_router
from routers.payments import router as payments_router
from routers.chat import router as chat_router
from routers.api_keys import router as api_keys_router
from routers.tickers import router as tickers_router
from routers.me import router as me_router
from routers.digest import router as digest_router
from routers.schedule import router as schedule_router
from routers.public import router as public_router
from routers.share import router as share_router
from routers.tokens import router as tokens_router
from routers.polymarket import router as polymarket_router
from api_docs import API_DESCRIPTION, API_CONTACT, API_LICENSE, API_VERSION, OPENAPI_TAGS, install_public_openapi
from data_layer import init_data_gateway
from utils.dates import today_utc_iso
from data_layer.market import MarketDataLayer
from data_layer.vendors.yf_session import close_yf_session
from services.analysis_service import AnalysisService
from services.analysis_executor import shutdown_analysis_executor
from services.report_service import ReportService
from services.edgar_service import get_edgar_service


# Holds the OS-level lock that elects a single scheduler-owning worker.
# Kept at module scope so the flock is held for the entire process lifetime.
_scheduler_lock_handle = None
_runtime_lock_handle = None


def _acquire_scheduler_leadership() -> bool:
    """Elect exactly one process to run the background schedulers.

    With ``uvicorn --workers N`` every worker imports this module and runs
    ``lifespan``, so without gating all N workers would start duplicate
    schedulers -- multiplying upstream fetches, cache writes, and digest emails,
    and causing cross-process SQLite lock contention on the data cache. We take
    an exclusive, non-blocking flock held for the lifetime of the process;
    whichever worker wins is the sole scheduler owner. The others serve
    requests only.

    ``RUN_SCHEDULER`` overrides the election: ``0``/``false`` never runs the
    schedulers (pure API worker), ``1``/``true`` forces this process to run them
    (a single-worker deploy or a dedicated scheduler process).
    """
    global _scheduler_lock_handle
    mode = os.environ.get("RUN_SCHEDULER", "auto").strip().lower()
    if mode in ("0", "false", "no"):
        return False
    if mode in ("1", "true", "yes"):
        return True
    # "auto": elect one worker via an exclusive file lock.
    try:
        import fcntl
    except ImportError:
        # Non-Unix (no flock): assume a single process and run the schedulers.
        return True
    lock_path = os.environ.get(
        "SCHEDULER_LOCK_PATH", str(Path(__file__).with_name(".scheduler.lock"))
    )
    try:
        handle = open(lock_path, "w")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # Another worker already holds the lock -> this worker is API-only.
        return False
    _scheduler_lock_handle = handle  # keep the handle alive to hold the lock
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize DB and start optional daily sync and market overview cache refresh."""
    from auth import validate_auth_configuration
    validate_auth_configuration()
    from database import engine
    from services.runtime_lock import acquire_runtime_lock
    global _runtime_lock_handle
    _runtime_lock_handle = acquire_runtime_lock(engine)
    # asyncio.to_thread() otherwise shares Python's default executor, sized
    # min(32, cpu_count+4) -- only 6 threads on prod's 2-CPU box. That's not
    # enough headroom for the app's ~45 to_thread call sites (vendor HTTP
    # fetches, SQLite cache I/O) to run concurrently without queuing behind
    # each other for up to ~30s at a time.
    loop = asyncio.get_running_loop()
    io_executor = ThreadPoolExecutor(
        max_workers=int(os.environ.get("FLOWDECK_THREAD_POOL_SIZE", "32")),
        thread_name_prefix="flowdeck-io",
    )
    loop.set_default_executor(io_executor)

    init_db()
    from services.data_cache import ensure_data_cache
    ensure_data_cache()
    from services.execution_recovery import recover_interrupted_work, reconcile_failed_charges
    recover_interrupted_work()
    # Financial reconciliation is required independently of optional content schedulers.
    from apscheduler.schedulers.background import BackgroundScheduler
    from services.paypal_service import reconcile_payments
    recovery_scheduler = BackgroundScheduler()
    recovery_scheduler.add_job(reconcile_payments, 'interval', minutes=2, max_instances=1)
    recovery_scheduler.add_job(reconcile_failed_charges, 'interval', minutes=2, max_instances=1)
    recovery_scheduler.start()
    scheduler = None
    is_scheduler_leader = _acquire_scheduler_leadership()
    if is_scheduler_leader:
        logger.info(
            "Scheduler leader elected (pid=%s); starting background jobs", os.getpid()
        )
    else:
        logger.info(
            "This worker (pid=%s) is API-only; background schedulers disabled",
            os.getpid(),
        )
    if is_scheduler_leader and os.environ.get("ENABLE_DAILY_SYNC", "true").lower() in ("true", "1", "yes"):
        try:
            from apscheduler.schedulers.background import BackgroundScheduler
            sync_time = os.environ.get("SYNC_SCHEDULE_TIME", "06:00").strip()
            parts = sync_time.split(":")
            hour = int(parts[0]) if parts else 6
            minute = int(parts[1]) if len(parts) > 1 else 0

            def _scheduled_sync_job():
                # UTC, like the start route's default, so a 23:30 UTC run on a
                # server ahead of UTC isn't refused by is_analysis_date_today.
                analysis_date = today_utc_iso()
                run_sync_major_tickers_background(analysis_date, analysis_service)

            scheduler = BackgroundScheduler()
            scheduler.add_job(_scheduled_sync_job, "cron", hour=hour, minute=minute)
            scheduler.start()
        except Exception as e:
            print(f"Failed to start daily sync scheduler: {e}")

    # Optional: refresh market overview cache every 5 min so Overview/Regional Map are warm
    if is_scheduler_leader and os.environ.get("ENABLE_MARKET_OVERVIEW_CACHE_REFRESH", "true").lower() in ("true", "1", "yes"):
        try:
            if scheduler is None:
                from apscheduler.schedulers.background import BackgroundScheduler
                scheduler = BackgroundScheduler()
            # Hard timeout (seconds) for each cache refresh job.  Movers regularly
            # takes 45–95 s; give it a generous 4-minute ceiling so it can never
            # hold the APScheduler slot across a full 5-minute interval cycle.
            _REFRESH_TIMEOUT = int(os.environ.get("MARKET_CACHE_REFRESH_TIMEOUT", "240"))

            def _run_refresh(fn: str) -> None:
                started_at = time.monotonic()

                def _timeout_handler(signum, frame):
                    raise TimeoutError(f"Market cache refresh '{fn}' exceeded {_REFRESH_TIMEOUT}s timeout")

                # SIGALRM is Unix-only and only works on the main thread
                use_alarm = (
                    hasattr(signal, "SIGALRM")
                    and threading.current_thread() is threading.main_thread()
                )
                if use_alarm:
                    old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
                    signal.alarm(_REFRESH_TIMEOUT)
                try:
                    from data_layer import get_data_gateway
                    gateway = get_data_gateway()
                    refresh_fn = getattr(gateway, fn, None)
                    if refresh_fn is None:
                        logger.warning("Market cache refresh skipped: gateway has no %s", fn)
                        return
                    logger.info("Starting market cache refresh: %s", fn)
                    refresh_fn()
                    logger.info(
                        "Completed market cache refresh: %s in %.2fs",
                        fn,
                        time.monotonic() - started_at,
                    )
                except TimeoutError:
                    logger.error(
                        "Market cache refresh (%s) killed after %ss timeout (elapsed: %.1fs)",
                        fn,
                        _REFRESH_TIMEOUT,
                        time.monotonic() - started_at,
                    )
                except Exception:
                    logger.exception("Market cache refresh (%s) failed", fn)
                finally:
                    if use_alarm:
                        signal.alarm(0)
                        signal.signal(signal.SIGALRM, old_handler)

            refresh_base = datetime.now()
            _JOB_KWARGS = dict(
                coalesce=True,           # collapse missed runs into one instead of stacking
                max_instances=1,         # never run the same job concurrently
                misfire_grace_time=60,   # drop a run if it missed its slot by >60 s
            )
            scheduler.add_job(
                partial(_run_refresh, "refresh_market_overview_cache"),
                "interval",
                minutes=5,
                id="market_overview_refresh",
                next_run_time=refresh_base,
                **_JOB_KWARGS,
            )
            scheduler.add_job(
                partial(_run_refresh, "refresh_market_movers_cache"),
                "interval",
                minutes=5,
                id="market_movers_refresh",
                next_run_time=refresh_base + timedelta(minutes=1),
                **_JOB_KWARGS,
            )
            scheduler.add_job(
                partial(_run_refresh, "refresh_homepage_widgets_cache"),
                "interval",
                minutes=5,
                id="homepage_widgets_refresh",
                next_run_time=refresh_base + timedelta(minutes=2),
                **_JOB_KWARGS,
            )
            if not scheduler.running:
                scheduler.start()
        except Exception as e:
            print(f"Failed to start market overview cache refresh: {e}")

    # Optional: scheduled jobs (currently User Daily Brief emails: daily/weekly digests)
    if is_scheduler_leader and os.environ.get("ENABLE_DIGEST_SCHEDULER", "false").lower() in ("true", "1", "yes"):
        try:
            if scheduler is None:
                from apscheduler.schedulers.background import BackgroundScheduler

                scheduler = BackgroundScheduler()

            from services.scheduler import run_scheduled_jobs

            def _run_scheduled_jobs_sync():
                """Wrapper to run async scheduled jobs in a thread-safe manner."""
                try:
                    # Get or create event loop for this thread
                    try:
                        loop = asyncio.get_event_loop()
                        if loop.is_closed():
                            loop = asyncio.new_event_loop()
                            asyncio.set_event_loop(loop)
                    except RuntimeError:
                        loop = asyncio.new_event_loop()
                        asyncio.set_event_loop(loop)
                    
                    # Run the coroutine
                    loop.run_until_complete(run_scheduled_jobs())
                except Exception:
                    logger.exception("Scheduled jobs execution failed")

            interval_minutes = int(os.environ.get("DIGEST_SCHEDULER_INTERVAL_MINUTES", "15"))
            scheduler.add_job(
                _run_scheduled_jobs_sync,
                "interval",
                minutes=interval_minutes,
                id="scheduled_jobs",
            )
            if not scheduler.running:
                scheduler.start()
        except Exception as e:
            print(f"Failed to start digest scheduler: {e}")

    # Optional: event-driven re-analysis. Re-runs a subscribed ticker's analysis when its
    # deterministic event signal is both high and much higher than at the last run, so a
    # stored report stops silently describing a stock that has moved on.
    #
    # Scheduled after the 06:00 daily sync on purpose: a ticker the sync just re-analyzed is
    # inside its cooldown and skipped rather than analyzed twice, which leaves the monitor's
    # attention for the subscribed tickers nothing else refreshes. Weekdays only -- the signal
    # is derived from market data that does not move over the weekend.
    #
    # Spend is bounded by COOLDOWN_HOURS in event_monitor_service: a ticker that fires cannot
    # fire again for three days after the run it started, whether that run completed or
    # failed, and never gets a second run while one is still queued or running.
    if is_scheduler_leader and os.environ.get("ENABLE_EVENT_MONITOR", "true").lower() in ("true", "1", "yes"):
        try:
            if scheduler is None:
                from apscheduler.schedulers.background import BackgroundScheduler

                scheduler = BackgroundScheduler()

            from database import SessionLocal
            from services.event_monitor_service import run_event_monitor

            def _run_event_monitor_job():
                db = SessionLocal()
                try:
                    logger.info("Event monitor run: %s", run_event_monitor(db))
                except Exception:
                    logger.exception("Event monitor run failed")
                finally:
                    db.close()

            scheduler.add_job(
                _run_event_monitor_job,
                "cron",
                hour=int(os.environ.get("EVENT_MONITOR_HOUR", "7")),
                day_of_week="mon-fri",
                id="event_monitor",
                coalesce=True,
                max_instances=1,
                misfire_grace_time=600,
            )
            if not scheduler.running:
                scheduler.start()
        except Exception as e:
            print(f"Failed to start event monitor scheduler: {e}")

    # Morning movement articles are separate from paid, unconditional daily briefs.
    if is_scheduler_leader and os.environ.get("ENABLE_WATCHLIST_UPDATES", "true").lower() in ("true", "1", "yes"):
        try:
            if scheduler is None:
                from apscheduler.schedulers.background import BackgroundScheduler
                scheduler = BackgroundScheduler()
            from database import SessionLocal
            from services.watchlist_update_service import run_watchlist_updates

            def _run_watchlist_updates_job():
                with SessionLocal() as db:
                    logger.info("Morning watchlist updates: %s", run_watchlist_updates(db))

            scheduler.add_job(
                _run_watchlist_updates_job, "interval", minutes=15,
                id="watchlist_updates", coalesce=True, max_instances=1,
                misfire_grace_time=600,
            )
            if not scheduler.running:
                scheduler.start()
        except Exception:
            logger.exception("Failed to start morning watchlist updates")

    yield
    if scheduler is not None:
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            pass
    try:
        analysis_service.request_stop_all()
    except Exception:
        logger.exception("Failed to signal active analyses during shutdown")
    finally:
        shutdown_analysis_executor()
    close_yf_session()
    io_executor.shutdown(wait=False)
    recovery_scheduler.shutdown(wait=False)


app = FastAPI(
    title="Flowdeck API",
    version=API_VERSION,
    summary="AI ticker analysis, market data, and deterministic event signals for agents.",
    description=API_DESCRIPTION,
    openapi_tags=OPENAPI_TAGS,
    contact=API_CONTACT,
    license_info=API_LICENSE,
    docs_url=None,
    redoc_url=None,
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

# PATCH is required: /api/me, /api/me/investor-profile, /api/subscriptions/{ticker}
# and the API key toggles are PATCH routes, and when the API has its own address
# the browser's pre-check refuses any method missing here. Kept as a fixed list
# (not "*") so only the methods the API actually serves are allowed.
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]

# CORS middleware - must be added before routes (origins from CORS_ORIGINS env or config)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=CORS_ALLOW_METHODS,
    allow_headers=["*"],
    expose_headers=["*"],
)

# Initialize services
report_service = ReportService()
analysis_service = AnalysisService()

# Initialize data layer (single entry point for all data access; owns cache + vendors)
init_data_gateway(
    market=MarketDataLayer(),
    reports=report_service,
    edgar=get_edgar_service(),
)

# Shared services for routers that need them (tickers, analyses)
app_services.set_services(analysis_service)

# Routers
app.include_router(data_router)
app.include_router(users_router)
app.include_router(subscriptions_router)
app.include_router(tickers_router)
app.include_router(analyses_router)
app.include_router(analyses_ws_router)
app.include_router(me_router)
app.include_router(digest_router)
app.include_router(schedule_router)
app.include_router(public_router)
app.include_router(share_router)
app.include_router(admin_router)
app.include_router(contact_router)
app.include_router(payments_router)
app.include_router(chat_router)
app.include_router(api_keys_router)
app.include_router(tokens_router)
app.include_router(polymarket_router)

install_public_openapi(app)


@app.get("/api/docs", include_in_schema=False)
async def api_docs():
    return get_scalar_api_reference(
        openapi_url="/api/openapi.json",
        title="Flowdeck API",
        scalar_js_url="https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.66.1",
        telemetry=False,
        show_developer_tools="never",
        persist_auth=True,
    )


@app.get("/", tags=["Platform"])
async def root():
    """Liveness marker. Not versioned; use /api/health for readiness checks."""
    return {"message": "Stock Dashboard API", "status": "running"}


@app.get("/health", tags=["Platform"])
async def health():
    """Process-only check, for internal use (Docker healthchecks).

    It only shows the process is up. It is not reachable through the public
    domain. For uptime monitors, use /api/health.
    """
    return {"status": "healthy", "service": "tradingagents-api"}


@app.get(
    "/api/health",
    tags=["Platform"],
    responses={503: {"description": "Backend is running but cannot reach its database."}},
)
def api_health():
    """Readiness check for external uptime monitors.

    /health is outside the /api prefix, so nginx never forwards it here and
    flowdeck.biz/health returns the SPA instead. This route is reachable
    publicly. Unlike /health it also queries the database, so a monitor goes
    red when the process is alive but broken. /health stays process-only on
    purpose: the Docker healthchecks use it, and a short DB hiccup shouldn't
    make Docker restart the container.
    """
    try:
        with database.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        # Log the cause but don't return it: this route is public.
        logger.exception("Health check: database unreachable")
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "service": "tradingagents-api", "database": "unreachable"},
        )
    return {"status": "healthy", "service": "tradingagents-api", "database": "ok"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8002,
        workers=1,
        log_config=str(Path(__file__).with_name("uvicorn_logging.json")),
    )
