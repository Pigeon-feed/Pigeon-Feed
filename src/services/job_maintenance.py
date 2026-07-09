"""Job-side janitor.

Split out of the former mixed news+jobs ``worker.cleanup_stuck_jobs_and_temp_files()``
when feed became jobs-only. Now only resets jobs stuck in 'processing' back to the
queue -- expired-job deletion is handled by the native Mongo TTL index on `expireAt`
(Phase 1 Stage I), so clear_expired_jobs is no longer called here.

The news half (content_items cleanup + temp media/cookie file deletion) is gone with
the insta/twitter split.
"""
from src.config import logger
from src.database.db import Database


def run_janitor() -> None:
    logger.info("Job janitor started", extra={"service": "JobJanitor", "event_category": "maintenance"})
    db = Database()
    db.cleanup_stuck_jobs(timeout_hours=1)
    logger.info("Job janitor complete", extra={"service": "JobJanitor", "event_category": "maintenance"})
