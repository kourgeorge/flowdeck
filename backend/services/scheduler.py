"""General scheduler utilities for time-based jobs.

Currently used to run and email User Daily Briefs (daily/weekly digests)
based on `UserSchedule`, but designed so additional schedule types can be
handled in the same loop in the future.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from api_docs import is_valid_ticker
from database import SessionLocal
from models.db_models import User, UserSchedule
from services.digest_service import run_and_store_digest
from services.email_service import send_daily_digest_email_to_user
from services.schedule_service import validate_timezone_name


logger = logging.getLogger(__name__)


# The briefing agent only looks at about 20 watchlist tickers, but the focus list
# used to have no limit: a 20 MB list was saved and then copied into every
# brief's report data. Same number as the 20-stock subscription limit. The
# schedule and digest routes enforce it on input; it lives here so the scheduler
# (a service) doesn't have to import from a router.
MAX_FOCUS_TICKERS = 20


def trim_stored_focus_tickers(values: Any) -> Optional[list[str]]:
    """Lenient version for rows saved before the limit existed.

    Those rows are not migrated, so readers drop invalid entries and keep the
    first MAX_FOCUS_TICKERS instead of failing the whole schedule.
    """
    if not isinstance(values, list):
        return None
    kept: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            continue
        ticker = raw.strip().upper()
        if is_valid_ticker(ticker) and ticker not in kept:
            kept.append(ticker)
            if len(kept) >= MAX_FOCUS_TICKERS:
                break
    return kept or None


def _get_default_timezone() -> str:
    return os.environ.get("DIGEST_DEFAULT_TIMEZONE", "UTC")


def _schedule_zone(schedule: UserSchedule, default_tz: ZoneInfo) -> ZoneInfo:
    """The zone a schedule runs in, or default_tz if its saved name can't load.

    _should_run_now uses this to pick the run day and run_scheduled_jobs uses it
    to pick which local day the digest covers; if the two ever disagreed, a
    digest would run on one day but be labelled with another. Rows saved before
    validation existed can hold names like "America" (a tz folder, which makes
    ZoneInfo raise IsADirectoryError), so those fall back instead of failing.
    """
    tz_name = schedule.timezone or _get_default_timezone()
    try:
        validate_timezone_name(tz_name)
        return ZoneInfo(tz_name)
    except Exception:
        return default_tz


def _stored_utc(value: datetime) -> datetime:
    """Read a time stored in a plain DateTime column as UTC.

    UserSchedule.last_executed_at has no timezone, so SQLite hands it back
    naive. Calling .astimezone() on a naive value reads it as the *server's*
    local time, which on a non-UTC host (e.g. a dev laptop in Europe/Athens)
    shifts the last run onto the wrong day and charges a digest twice.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _saved_after(schedule: UserSchedule, scheduled_dt: datetime, now_utc: datetime) -> bool:
    """True if the schedule was saved after this period's scheduled time.

    A schedule saved after its time (e.g. "Mondays 9:00" saved on Friday) has
    never run, so without this it would be due on the very next 15-minute tick
    and charge a digest right after saving. The owner chose that it waits for
    its next real time instead, so the save counts like a run for this period.
    One saved before its time but missed (server down) still catches up late.
    Editing an existing schedule after its time skips this period the same way.
    """
    updated_at = getattr(schedule, "updated_at", None)
    if not updated_at:
        return False
    saved = _stored_utc(updated_at)
    # A save time later than this tick can't be a real "saved after its time"
    # (clock skew, or a tick run with a fixed clock as in test_scheduler_jobs),
    # so it is not trusted to hold the run back.
    if saved > now_utc:
        return False
    return saved > scheduled_dt


def _should_run_now(now_utc: datetime, schedule: UserSchedule, default_tz: ZoneInfo) -> bool:
    """
    Return True if this schedule should run on this tick.

    Semantics:
    - Daily digests: run at/after the configured local time once per local day.
    - Weekly digests: run at/after the configured local weekday+time once per local ISO week.

    This is more tolerant than strict cron matching, so it still works even when
    the APScheduler interval does not land exactly on the scheduled minute.
    """
    expr = (schedule.cron_expression or "").strip()
    if not expr:
        return False

    fields = expr.split()
    if len(fields) != 5:
        return False

    minute_f, hour_f, _dom_f, _month_f, dow_f = fields
    try:
        scheduled_minute = int(minute_f)
        scheduled_hour = int(hour_f)
    except ValueError:
        return False

    tz = _schedule_zone(schedule, default_tz)

    now_local = now_utc.astimezone(tz).replace(second=0, microsecond=0)

    # Compute local datetime for the scheduled time in the current period (day or week).
    if schedule.schedule_type == "daily_digest":
        scheduled_dt = now_local.replace(hour=scheduled_hour, minute=scheduled_minute, second=0, microsecond=0)

        # If we've already run once today in local time, skip.
        if schedule.last_executed_at:
            last_local = _stored_utc(schedule.last_executed_at).astimezone(tz)
            if last_local.date() == now_local.date():
                return False

        if _saved_after(schedule, scheduled_dt, now_utc):
            return False

        # Run if we've reached or passed the scheduled time today.
        return now_local >= scheduled_dt

    if schedule.schedule_type == "weekly_digest":
        # Determine scheduled weekday from cron (0-6, matching Python's Monday=0..Sunday=6).
        dow_f = dow_f.strip()
        try:
            scheduled_weekday = int(dow_f)
        except ValueError:
            # Fallback: if invalid weekday, do not run.
            return False

        # Local ISO week/year for "once per week" semantics.
        iso_year, iso_week, _iso_dow = now_local.isocalendar()

        if schedule.last_executed_at:
            last_local = _stored_utc(schedule.last_executed_at).astimezone(tz)
            last_year, last_week, _ = last_local.isocalendar()
            # Already ran in this ISO week.
            if (last_year, last_week) == (iso_year, iso_week):
                return False

        # Compute the scheduled date for this week.
        # now_local.weekday(): 0=Mon..6=Sun
        today_weekday = now_local.weekday()
        # Start of this week (Monday).
        start_of_week = now_local.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        ) - timedelta(days=today_weekday)
        scheduled_date = start_of_week + timedelta(days=scheduled_weekday)
        scheduled_dt = scheduled_date.replace(
            hour=scheduled_hour,
            minute=scheduled_minute,
            second=0,
            microsecond=0,
        )

        if _saved_after(schedule, scheduled_dt, now_utc):
            return False

        # Run if we've reached or passed the scheduled datetime this week.
        return now_local >= scheduled_dt

    # Unknown schedule_type – be conservative and do not run.
    return False


async def run_scheduled_jobs() -> None:
    """
    Entry point for APScheduler.

    - Finds active schedules (currently daily/weekly digests).
    - For each matching schedule, runs the job (digest generation) and sends email.
    - Updates last_executed_at for successfully executed schedules.
    """
    now_utc = datetime.now(timezone.utc)
    default_tz_name = _get_default_timezone()
    default_tz = ZoneInfo(default_tz_name)

    logger.info(
        "Scheduled jobs tick at %s (default_tz=%s)",
        now_utc.isoformat(),
        default_tz_name,
    )

    db = SessionLocal()
    try:
        schedules = (
            db.query(UserSchedule)
            .join(User, User.id == UserSchedule.user_id)
            .filter(
                UserSchedule.enabled.is_(True),
                UserSchedule.schedule_type.in_(["daily_digest", "weekly_digest"]),
                User.email.isnot(None),
            )
            .all()
        )

        logger.info(
            "Found %d active user schedules for digest processing",
            len(schedules),
        )

        processed_count = 0

        for schedule in schedules:
            try:
                if not _should_run_now(now_utc, schedule, default_tz):
                    continue

                # Mark as executed IMMEDIATELY to prevent duplicate runs on the same tick
                # or if the process crashes/fails. We update this timestamp before attempting
                # the digest generation to ensure we don't retry on every scheduler tick.
                # Store naive UTC so the column means the same thing on every
                # database backend; _stored_utc() reads it back as UTC.
                schedule.last_executed_at = now_utc.astimezone(timezone.utc).replace(tzinfo=None)
                db.commit()

                tz = _schedule_zone(schedule, default_tz)

                span_type = "daily" if schedule.schedule_type == "daily_digest" else "weekly"

                user = db.query(User).filter(User.id == schedule.user_id).first()
                if not user or not user.email:
                    logger.warning(
                        "Skipping schedule_id=%s: user not found or no email",
                        schedule.id,
                    )
                    continue

                now_local = now_utc.astimezone(tz)
                digest_date = now_local.date().isoformat()

                # Decode any digest-specific metadata from the schedule.
                import json

                metadata = {}
                if schedule.metadata_json:
                    try:
                        metadata = json.loads(schedule.metadata_json) or {}
                    except Exception:
                        metadata = {}

                user_note = metadata.get("user_note")
                narrative_style = metadata.get("narrative_style")
                # Rows saved before T-487 aren't migrated and may hold a huge or
                # junk list; trim it here so it isn't copied into every brief.
                user_focus_tickers = trim_stored_focus_tickers(metadata.get("user_focus_tickers"))

                logger.info(
                    "Starting scheduled digest: user_id=%s schedule_id=%s span=%s date=%s",
                    user.id,
                    schedule.id,
                    span_type,
                    digest_date,
                )

                result, _meta, execution_id, _slot = await run_and_store_digest(
                    db,
                    user.id,
                    digest_date=digest_date,
                    span_type=span_type,
                    user_note=user_note,
                    narrative_style=narrative_style,
                    user_focus_tickers=user_focus_tickers,
                )

                if execution_id:
                    ok = send_daily_digest_email_to_user(execution_id, user.email)
                    if ok:
                        processed_count += 1
                        logger.info(
                            "Scheduled digest sent successfully: user_id=%s execution_id=%s span=%s",
                            user.id,
                            execution_id,
                            span_type,
                        )
                    else:
                        logger.warning(
                            "Scheduled digest email failed to send: user_id=%s execution_id=%s",
                            user.id,
                            execution_id,
                        )
                else:
                    logger.warning(
                        "Scheduled digest generation returned no execution_id: user_id=%s",
                        user.id,
                    )
            except Exception:
                logger.exception("Scheduled digest run failed for schedule_id=%s", schedule.id)
                db.rollback()
    finally:
        db.close()

    logger.info(
        "Scheduled jobs tick complete at %s; digests sent: %d",
        datetime.now(timezone.utc).isoformat(),
        processed_count,
    )

