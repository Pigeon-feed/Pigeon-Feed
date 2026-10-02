import asyncio
import aiohttp
import time
from typing import List, Optional
from src.database.db import Database
from src.database.schemas import JobSchema, RssFeedSchema
from src.config import logger
from src.discovery.feed_parser import JobFeedParser

# --- CONFIGURABLE CONSTANTS ---
MAX_CONCURRENT_FEEDS = 8
DELAY_BETWEEN_FEEDS = 2  # seconds
CLIENT_TIMEOUT_SECONDS = 60

class JobDiscovererService:
    def __init__(self):
        self.db = Database()
        self.semaphore = asyncio.Semaphore(MAX_CONCURRENT_FEEDS)
        
    async def _fetch_with_staggering(self, feed: RssFeedSchema, parser: JobFeedParser, batch_run_id: str) -> List[JobSchema]:
        """Fetch single feed with semaphore + jittered delay."""
        async with self.semaphore:
            # Jittered delay for natural request spacing (1-2s)
            jitter = (hash(feed.id) % 1000) / 1000.0
            await asyncio.sleep(DELAY_BETWEEN_FEEDS + jitter)
            
            start_time = time.time()
            logger.info("Starting feed fetch", extra={
                "service": "JobDiscoverer", "feed_id": feed.id,
                "batch_run_id": batch_run_id, "event_category": "job_discovery"
            })
            
            try:
                jobs = await parser.parse_feed(feed)
                # RSS entries carry only a title and a link; they go to the listing archive
                # like every other fetched row, keyed by the link (a title alone is not a job).
                from src import archive
                archive.record("rss", (
                    ({"title": job.title, "url": job.job_url, "feed_link": job.source_url,
                      "platform": job.source, "published": job.published_time},
                     {"title": job.title, "fallback": job.job_url})
                    for job in jobs), board=str(feed.id)[:200])
                duration = (time.time() - start_time) * 1000
                logger.info("Feed processed successfully", extra={
                    "service": "JobDiscoverer", "feed_id": feed.id,
                    "jobs_found": len(jobs), "duration_ms": duration,
                    "batch_run_id": batch_run_id, "status": "success"
                })
                return jobs
            except Exception as e:
                duration = (time.time() - start_time) * 1000
                logger.exception("Feed processing failed", extra={
                    "feed_id": feed.id, "duration_ms": duration,
                    "batch_run_id": batch_run_id, "status": "failed"
                })
                return []
            finally:
                # Always mark feed as checked regardless of success
                self.db.mark_rss_feed_checked(feed.id)
    
    async def run_once(self, batch_run_id: Optional[str] = None):
        """Main discovery run with proper staggering."""
        if batch_run_id is None:
            batch_run_id = str(int(time.time()))
            
        start_time = time.time()
        logger.info("Discovery run started", extra={
            "service": "JobDiscoverer", "batch_run_id": batch_run_id,
            "event_category": "job_lifecycle", "pipeline_stage": "discovery"
        })
        
        active_feeds = self.db.get_all_active_rss_feeds(batch_run_id=batch_run_id)
        if not active_feeds:
            duration_ms = (time.time() - start_time) * 1000
            logger.info("No active feeds found", extra={
                "service": "JobDiscoverer", "duration_ms": duration_ms,
                "batch_run_id": batch_run_id, "status": "no_content"
            })
            return
        
        logger.info("Retrieved active feeds", extra={
            "service": "JobDiscoverer", "feed_count": len(active_feeds),
            "batch_run_id": batch_run_id
        })
        
        # Configure shared HTTP session with conservative limits
        timeout = aiohttp.ClientTimeout(total=CLIENT_TIMEOUT_SECONDS, connect=10)
        connector = aiohttp.TCPConnector(
            limit=MAX_CONCURRENT_FEEDS, 
            limit_per_host=MAX_CONCURRENT_FEEDS
        )
        
        all_new_jobs = []
        async with aiohttp.ClientSession(
            timeout=timeout, 
            connector=connector,
            headers={"User-Agent": "JobDiscoverer/1.0 (Python/Aiohttp)"}
        ) as session:
            parser = JobFeedParser(session)
            
            # Create staggered tasks
            tasks = [
                self._fetch_with_staggering(feed, parser, batch_run_id)
                for feed in active_feeds
            ]
            
            # Process as tasks complete (memory efficient)
            for coro in asyncio.as_completed(tasks):
                try:
                    jobs = await coro
                    if isinstance(jobs, list):
                        all_new_jobs.extend(jobs)
                except Exception as e:
                    logger.error("Task completion failed", extra={
                        "service": "JobDiscoverer", "error": str(e),
                        "batch_run_id": batch_run_id
                    })
        
        # Bulk save jobs
        duration_ms = (time.time() - start_time) * 1000
        if all_new_jobs:
            try:
                added_count = self.db.add_jobs(all_new_jobs)
                logger.info("Discovery completed successfully", extra={
                    "service": "JobDiscoverer", "discovered_count": len(all_new_jobs),
                    "added_count": added_count, "duration_ms": duration_ms,
                    "batch_run_id": batch_run_id, "status": "success"
                })
            except Exception as e:
                logger.exception("Failed to save jobs", extra={
                    "service": "JobDiscoverer", "job_count": len(all_new_jobs),
                    "duration_ms": duration_ms, "batch_run_id": batch_run_id
                })
        else:
            logger.info("Discovery completed, no new jobs", extra={
                "service": "JobDiscoverer", "duration_ms": duration_ms,
                "batch_run_id": batch_run_id, "status": "no_content"
            })

# For standalone testing
async def main():
    service = JobDiscovererService()
    while True:
        try:
            await service.run_once()
        except Exception as e:
            logger.exception("Critical error in service loop", extra={
                "service": "JobDiscoverer", "status": "failed"
            })
        await asyncio.sleep(20 * 60)  # 20 minutes

if __name__ == "__main__":
    asyncio.run(main())
