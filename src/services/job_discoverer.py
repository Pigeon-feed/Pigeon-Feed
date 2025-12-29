import asyncio
import aiohttp
from typing import List
from src.database.db import Database
from src.database.schemas import JobSchema, RssFeedSchema
from src.logging_config import get_category_logger

# Use a category logger for job_discoverer logs
logger = get_category_logger("job_discoverer")
from src.fetchers import jobs as job_fetcher

# --- CONFIGURABLE CONSTANTS ---
MAX_CONCURRENT_FEEDS = 10
CLIENT_TIMEOUT_SECONDS = 60
SERVICE_SLEEP_MINUTES = 30

class JobDiscovererService:
    def __init__(self):
        self.db = Database()
        # The fetcher map is simplified as the logic is now self-contained
        self.fetcher_map = {
            "google_alert": job_fetcher.fetch_and_process_google_alert_rss,
            "default": job_fetcher.fetch_and_process_google_alert_rss,
        }
        # Semaphore to limit concurrent feed processing
        self.feed_semaphore = asyncio.Semaphore(MAX_CONCURRENT_FEEDS)
        logger.info("✅ JobDiscovererService initialized.")

    async def _process_feed_safely(
        self, session: aiohttp.ClientSession, feed: RssFeedSchema
    ) -> List[JobSchema]:
        """
        A wrapper to process a single feed using a semaphore and robust error handling.
        """
        async with self.feed_semaphore:
            logger.info(f"Processing feed: {feed.id}")
            try:
                # Get the correct fetcher function for the feed's platform
                fetcher_func = self.fetcher_map.get(feed.platform, self.fetcher_map["default"])
                
                # The fetcher now handles both fetching and processing
                return await fetcher_func(session, feed)
            
            except Exception as e:
                # This is a final catch-all for unexpected errors within the fetcher
                logger.error(f"An unexpected exception occurred while processing feed {feed.id}: {e}", exc_info=True)
                return []
            finally:
                # IMPORTANT: Mark feed as checked to prevent it from blocking the queue
                # if it's permanently broken.
                self.db.mark_rss_feed_checked(feed.id)


    async def run_once(self):
        """
        Fetches all active feeds from the database and processes them concurrently.
        """
        logger.info("🚀 Starting Job Discoverer service run...")
        
        active_feeds = self.db.get_all_active_rss_feeds()
        if not active_feeds:
            logger.info("✅ No active job feeds found. Run complete.")
            return

        logger.info(f"Found {len(active_feeds)} active feeds to process.")
        all_new_jobs: List[JobSchema] = []
        
        # Configure a shared client session with a timeout and a standard user-agent
        timeout = aiohttp.ClientTimeout(total=CLIENT_TIMEOUT_SECONDS)
        headers = {"User-Agent": "JobDiscoverer/1.0 (Python/Aiohttp)"}

        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            # Create a task for each feed to be processed
            feed_tasks = [self._process_feed_safely(session, feed) for feed in active_feeds]
            
            # asyncio.gather runs all tasks concurrently and collects their results
            # return_exceptions=True ensures that one failed task doesn't stop the others
            list_of_job_lists = await asyncio.gather(*feed_tasks, return_exceptions=True)
            
            for result in list_of_job_lists:
                if isinstance(result, list):
                    all_new_jobs.extend(result)
                elif isinstance(result, Exception):
                    # This logs exceptions that might have slipped past the inner handler
                    logger.error(f"A gathered task failed with an exception: {result}", exc_info=False)

        if not all_new_jobs:
            logger.info("✅ Job discoverer run complete. No new jobs were found.")
            return

        logger.info(f"Discovered a total of {len(all_new_jobs)} new jobs across all feeds.")

        try:
            # Add discovered jobs to the database in a single transaction
            added_count = self.db.add_jobs(all_new_jobs)
            logger.info(f"Successfully saved {added_count} new jobs to the database.")
            
        except Exception as e:
            logger.critical(f"Failed to save jobs to the database: {e}", exc_info=True)

        logger.info("🎉 Job discoverer run complete.")


async def main():
    """Main function to run the service in a continuous loop."""
    service = JobDiscovererService()
    while True:
        try:
            await service.run_once()
        except Exception as e:
            # Catches critical errors in the main run_once logic (e.g., DB connection failure)
            logger.critical(f"A critical error occurred in the main service loop: {e}", exc_info=True)
        
        sleep_seconds = SERVICE_SLEEP_MINUTES * 60
        logger.info(f"--- Run finished. Sleeping for {SERVICE_SLEEP_MINUTES} minutes. ---")
        await asyncio.sleep(sleep_seconds)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Service stopped by user.")