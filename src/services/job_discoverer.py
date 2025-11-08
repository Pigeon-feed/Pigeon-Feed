import asyncio
import aiohttp
from typing import List
from src.database.db import Database
from src.database.schemas import JobSchema, RssFeedSchema
from src.config import logger
from src.notifier.bot_api_client import BotApiClient
from src.fetchers import jobs as job_fetcher
from src.processors import jobs as job_processor

# --- ROBUSTNESS: Define constants for better control ---
MAX_CONCURRENT_SCRAPES = 20 
CLIENT_TIMEOUT_SECONDS = 30 

class JobDiscovererService:
    def __init__(self):
        self.db = Database()
        self.fetcher_map = {
            "google_alert": job_fetcher.fetch_google_alert_rss,
            # Add other platforms like "remoteok_api" here if you have them
        }
        self.processor_map = {
            "google_alert": job_processor.process_rss_entry,
            # "remoteok_api": job_processor.process_remoteok_entry,
        }
        # --- ROBUSTNESS: Add a semaphore for rate limiting ---
        self.scraper_semaphore = asyncio.Semaphore(MAX_CONCURRENT_SCRAPES)
        logger.info("✅ JobDiscovererService initialized.")

    async def _process_single_job_entry(
        self, session: aiohttp.ClientSession, entry: dict, feed: RssFeedSchema, processor
    ):
        """A wrapper to process a single job entry using the semaphore."""
        async with self.scraper_semaphore:
            # The semaphore ensures that no more than MAX_CONCURRENT_SCRAPES
            # of this function run at the same time.
            return await processor(session, entry, feed)

    async def _process_feed(
        self, session: aiohttp.ClientSession, feed: RssFeedSchema
    ):
        """Fetches and processes all entries for a single feed."""
        logger.info(f"Processing feed: {feed.id} (Category: {feed.category})")
        
        fetcher = self.fetcher_map.get(feed.platform, self.fetcher_map.get("google_alert"))
        processor = self.processor_map.get(feed.platform, self.processor_map.get("google_alert"))
        
        if not fetcher or not processor:
            logger.error(f"No fetcher/processor for platform '{feed.platform}'")
            return []

        entries = await fetcher(session, feed.id)
        if not entries:
            logger.info(f"No new entries for feed: {feed.id}")
            return []

        logger.info(f"Processing {len(entries)} entries from {feed.id} concurrently...")
        
        # --- ROBUSTNESS: Use the semaphore-wrapped processor ---
        tasks = [
            self._process_single_job_entry(session, entry, feed, processor)
            for entry in entries
        ]
        processed_jobs = await asyncio.gather(*tasks)
        
        valid_jobs = [job for job in processed_jobs if job is not None]
        logger.info(f"Found {len(valid_jobs)} valid new jobs from {feed.id}")
        
        return valid_jobs

    async def run_once(self):
        """
        Main entry point. Fetches ALL active feeds and processes them concurrently.
        """
        logger.info("🚀 Starting Job discoverer service run...")
        
        active_feeds = self.db.get_all_active_rss_feeds()
        if not active_feeds:
            logger.info("✅ No active job feeds found in the database.")
            return

        all_new_jobs: List[JobSchema] = []
        
        # --- ROBUSTNESS: Add a global timeout to the session ---
        timeout = aiohttp.ClientTimeout(total=CLIENT_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(headers={"User-Agent": "PigeonBot-Job-Fetcher/1.0"}, timeout=timeout) as session:
            
            feed_tasks = [self._process_feed(session, feed) for feed in active_feeds]
            results = await asyncio.gather(*feed_tasks, return_exceptions=True) # Continue even if one feed fails
            
            for i, result in enumerate(results):
                feed = active_feeds[i]
                if isinstance(result, Exception):
                    logger.error(f"Failed to process feed {feed.id} due to an error: {result}", exc_info=False)
                elif result: # if job_list is not empty
                    all_new_jobs.extend(result)
                
                # Mark as checked regardless of success or failure to avoid retry loops on broken feeds
                self.db.mark_rss_feed_checked(feed.id)

        if not all_new_jobs:
            logger.info("✅ Job discoverer run complete. No new jobs found.")
            return

        try:
            added_count = self.db.add_jobs(all_new_jobs)
            logger.info(f"Saved {added_count} new jobs to the database.")
            
            if added_count > 0:
                logger.info("Triggering Telegram Bot to send new jobs...")
                # bot_client = BotApiClient() ...
        except Exception as e:
            logger.error(f"Failed to save jobs to database: {e}", exc_info=True)

        logger.info("\n🎉 Job discoverer run complete.")


# --- ROBUSTNESS: Add a main execution loop for continuous running ---
async def main():
    """Main function to run the service in a continuous loop."""
    service = JobDiscovererService()
    while True:
        try:
            await service.run_once()
        except Exception as e:
            logger.error(f"An unexpected error occurred in the main loop: {e}", exc_info=True)
        
        sleep_duration = 30 * 60  # 30 minutes
        logger.info(f"--- Run finished. Sleeping for {sleep_duration / 60} minutes. ---")
        await asyncio.sleep(sleep_duration)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Service stopped by user.")