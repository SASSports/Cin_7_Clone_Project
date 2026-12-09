"""Long-running scheduler process: full sync on a cron, quick sync on an interval."""

import logging

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from app.config import get_settings
from app.db import init_db, session_scope
from app.models import AccessLog, ApiClientUsage, SyncRun, UserSession
from app.sync.service import run_sync

log = logging.getLogger("app.worker")


def prune() -> None:
    """Delete access log rows past retention, old usage counters and expired console sessions."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=get_settings().access_log_retention_days)
    with session_scope() as s:
        logs = s.execute(delete(AccessLog).where(AccessLog.ts < cutoff)).rowcount
        s.execute(delete(ApiClientUsage).where(ApiClientUsage.day < cutoff.date()))
        sessions = s.execute(delete(UserSession).where(UserSession.expires_at < now)).rowcount
        s.commit()
    log.info("Pruned %s access log rows and %s expired sessions", logs, sessions)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    init_db()

    with session_scope() as s:
        has_full = s.scalar(
            select(func.count()).select_from(SyncRun).where(SyncRun.kind == "full", SyncRun.status == "success")
        )
    if not has_full:
        log.info("No successful full sync found; running initial full sync now")
        run_sync("full")

    scheduler = BlockingScheduler(timezone=settings.sync_timezone)
    common = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 3600}
    scheduler.add_job(
        run_sync, CronTrigger(hour=settings.full_sync_cron_hours, minute=0), args=["full"], id="full", **common
    )
    if settings.quick_sync_interval_minutes > 0:
        scheduler.add_job(
            run_sync,
            IntervalTrigger(minutes=settings.quick_sync_interval_minutes),
            args=["quick"],
            id="quick",
            **common,
        )
    scheduler.add_job(prune, CronTrigger(hour=3, minute=30), id="prune", **common)
    log.info(
        "Scheduler started: full sync at hours %s (%s), quick sync every %s min",
        settings.full_sync_cron_hours, settings.sync_timezone, settings.quick_sync_interval_minutes,
    )
    scheduler.start()


if __name__ == "__main__":
    main()
