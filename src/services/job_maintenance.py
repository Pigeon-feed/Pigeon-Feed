"""Job-side janitor.

Split out of the former mixed news+jobs ``worker.cleanup_stuck_jobs_and_temp_files()``
when feed became jobs-only:
  - resets jobs stuck in 'processing' back to the queue
  - clears expired jobs (this half is superseded by a native Mongo TTL index in
    Phase 1 Stage I; kept here until that lands so behaviour is preserved)

The news half (content_items cleanup + temp media/cookie file deletion) is gone with
the insta/twitter split.
"""
from src.config import logger
from src.database.db import Database


def run_janitor() -> None:
    logger.info("Job janitor started", extra={"service": "JobJanitor", "event_category": "maintenance"})
    db = Database()
    db.cleanup_stuck_jobs(timeout_hours=1)
    db.clear_expired_jobs(days_old=15)
    logger.info("Job janitor complete", extra={"service": "JobJanitor", "event_category": "maintenance"})
