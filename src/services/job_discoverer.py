import asyncio
import aiohttp
import time
from typing import List, Optional
from src.database.db import Database
from src.database.schemas import JobSchema, RssFeedSchema
from src.config import logger
from src.fetchers import jobs_urls as job_fetcher

# --- CONFIGURABLE CONSTANTS ---
MAX_CONCURRENT_FEEDS = 10
CLIENT_TIMEOUT_SECONDS = 60
SERVICE_SLEEP_MINUTES = 30

class JobDiscovererService:
    def __init__(self):
        self.db = Database()
        # Semaphore to limit concurrent feed processing
        self.feed_semaphore = asyncio.Semaphore(MAX_CONCURRENT_FEEDS)
        logger.info("JobDiscovererService initialized", extra={
            "service": "JobDiscoverer",
            "event_category": "initialization",
            "max_concurrent_feeds": MAX_CONCURRENT_FEEDS
        })

    async def _process_feed_safely(
        self, processor: job_fetcher.JobFeedProcessor, feed: RssFeedSchema, batch_run_id: Optional[str] = None
    ) -> List[JobSchema]:
        """
        A wrapper to process a single feed using a semaphore and robust error handling.
        """
        async with self.feed_semaphore:
            start_time = time.time()
            logger.info("Processing feed started", extra={
                "service": "JobDiscoverer",
                "feed_id": feed.id,
                "event_category": "job_discovery",
                "pipeline_stage": "discovery",
                "batch_run_id": batch_run_id,
            })
            try:
                # Instantiate the fetcher/processor with the active session and pass the feed
                return await processor.fetch_and_process_feed(feed)
            
            except Exception as e:
                duration_ms = (time.time() - start_time) * 1000
                logger.exception("Unexpected error processing feed", extra={
                    "service": "JobDiscoverer",
                    "feed_id": feed.id,
                    "event_category": "job_discovery",
                    "pipeline_stage": "discovery",
                    "duration_ms": duration_ms,
                    "status": "failed",
                    "batch_run_id": batch_run_id,
                })
                return []
            finally:
                # IMPORTANT: Mark feed as checked to prevent it from blocking the queue
                # if it's permanently broken.
                self.db.mark_rss_feed_checked(feed.id)


    async def run_once(self, batch_run_id: Optional[str] = None):
        """
        Fetches all active feeds from the database and processes them concurrently.
        """
        start_time = time.time()
        logger.info("Job discoverer service run started", extra={
            "service": "JobDiscoverer",
            "event_category": "job_lifecycle",
            "pipeline_stage": "discovery",
            "batch_run_id": batch_run_id,
        })
        
        active_feeds = self.db.get_all_active_rss_feeds(batch_run_id=batch_run_id)
        if not active_feeds:
            duration_ms = (time.time() - start_time) * 1000
            logger.info("Job discoverer run completed, no feeds", extra={
                "service": "JobDiscoverer",
                "event_category": "job_lifecycle",
                "pipeline_stage": "discovery",
                "duration_ms": duration_ms,
                "status": "no_content",
                "batch_run_id": batch_run_id,
            })
            return

        logger.info("Active feeds retrieved", extra={
            "service": "JobDiscoverer",
            "feed_count": len(active_feeds),
            "event_category": "job_discovery",
            "batch_run_id": batch_run_id,
        })
        
        all_new_jobs: List[JobSchema] = []
        
        # Configure a shared client session with a timeout and a standard user-agent
        timeout = aiohttp.ClientTimeout(total=CLIENT_TIMEOUT_SECONDS, connect=10)
        headers = {"User-Agent": "JobDiscoverer/1.0 (Python/Aiohttp)"}

        connector = aiohttp.TCPConnector(limit=MAX_CONCURRENT_FEEDS, limit_per_host=MAX_CONCURRENT_FEEDS)
        async with aiohttp.ClientSession(headers=headers, timeout=timeout, connector=connector) as session:
            processor = job_fetcher.JobFeedProcessor(session)

            # Create tasks and stream results as they complete to reduce memory pressure
            tasks = [asyncio.create_task(self._process_feed_safely(processor, feed, batch_run_id=batch_run_id)) for feed in active_feeds]
            for coro in asyncio.as_completed(tasks):
                try:
                    result = await coro
                    if isinstance(result, list):
                        all_new_jobs.extend(result)
                except Exception as e:
                    logger.error("A feed task failed", extra={
                        "service": "JobDiscoverer",
                        "error": str(e),
                        "event_category": "job_discovery"
                    })

        if not all_new_jobs:
            duration_ms = (time.time() - start_time) * 1000
            logger.info("Job discoverer run completed, no new jobs", extra={
                "service": "JobDiscoverer",
                "event_category": "job_lifecycle",
                "pipeline_stage": "discovery",
                "duration_ms": duration_ms,
                "status": "no_content",
                "batch_run_id": batch_run_id,
            })
            return

        logger.info("Jobs discovered", extra={
            "service": "JobDiscoverer",
            "job_count": len(all_new_jobs),
            "event_category": "job_discovery",
            "batch_run_id": batch_run_id,
        })

        try:
            # Add discovered jobs to the database in a single transaction
            added_count = self.db.add_jobs(all_new_jobs)
            duration_ms = (time.time() - start_time) * 1000
            logger.info("Job discoverer run completed successfully", extra={
                "service": "JobDiscoverer",
                "discovered_count": len(all_new_jobs),
                "added_count": added_count,
                "event_category": "job_lifecycle",
                "pipeline_stage": "discovery",
                "duration_ms": duration_ms,
                "status": "success",
                "batch_run_id": batch_run_id,
            })
            
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Failed to save jobs to database", extra={
                "service": "JobDiscoverer",
                "job_count": len(all_new_jobs),
                "event_category": "job_lifecycle",
                "pipeline_stage": "discovery",
                "duration_ms": duration_ms,
                "status": "failed",
                "batch_run_id": batch_run_id,
            })

# for testing purposes
async def main():
    """Main function to run the service in a continuous loop."""
    service = JobDiscovererService()
    while True:
        try:
            await service.run_once()
        except Exception as e:
            # Catches critical errors in the main run_once logic (e.g., DB connection failure)
            logger.exception("Critical error in service loop", extra={
                "service": "JobDiscoverer",
                "event_category": "job_lifecycle",
                "status": "failed"
            })
        
        sleep_seconds = SERVICE_SLEEP_MINUTES * 60
        logger.info("Service cycle completed, sleeping", extra={
            "service": "JobDiscoverer",
            "sleep_minutes": SERVICE_SLEEP_MINUTES,
            "event_category": "service_management"
        })
        await asyncio.sleep(sleep_seconds)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Service stopped by user", extra={
            "service": "JobDiscoverer",
            "event_category": "service_management"
        })