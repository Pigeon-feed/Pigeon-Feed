import asyncio
import threading
from src.config import Config, logger
from apscheduler.schedulers.blocking import BlockingScheduler
from src.services.insta_discoverer import InstaDiscovererService
from src.services.worker import WorkerService, cleanup_stuck_jobs_and_temp_files

from src.notifier.bot_listener import main as run_bot_listener_async
from src.services.twitter_discoverer import TwitterDiscovererService

def bot_listener_wrapper():
    """Wrapper to run the async bot listener in its own event loop."""
    try:
        # This creates a new event loop for this thread
        asyncio.run(run_bot_listener_async())
    except Exception as e:
        logger.critical(f"Telegram bot listener crashed: {e}", exc_info=True)

try:
    twitter_discoverer = TwitterDiscovererService()
except Exception as e:
    logger.critical(f"Failed to initialize TwitterDiscovererService: {e}")
    # Handle critical init failure if necessary
    twitter_discoverer = None

def run_twitter_job():
    """Wrapper to run the async Twitter discoverer job."""
    if twitter_discoverer:
        try:
            logger.info("--- 🐦 Starting Twitter discoverer job... ---")
            # This creates a new event loop just for this job run
            asyncio.run(twitter_discoverer.run_once())
            logger.info("--- 🐦 Twitter discoverer job complete. ---")
        except Exception as e:
            logger.error(f"Twitter discoverer job failed: {e}", exc_info=True)
    else:
        logger.error("Twitter discoverer is not initialized. Skipping job.")


if __name__ == "__main__":
    # 1. Validate config first
    logger.info("Validating configuration...")
    Config.validate()
    logger.info("Configuration valid.")

    # Start the Telegram bot listener in a background thread
    logger.info("Starting Telegram bot listener in a background thread...")
    # Use the synchronous wrapper as the target
    bot_thread = threading.Thread(target=bot_listener_wrapper)
    bot_thread.daemon = True
    bot_thread.start()
    logger.info("Telegram bot listener is running.")

    # 2. Instantiate (synchronous) services
    logger.info("Initializing services...")
    insta_discoverer = InstaDiscovererService()
    worker = WorkerService()

    # 3. Initialize scheduler
    scheduler = BlockingScheduler()
    logger.info("🚀 Starting the Content Processing Scheduler.")

    # Job 1: The Discoverer (Scout) - Sync
    scheduler.add_job(
        insta_discoverer.run_once, "interval", minutes=50, id="insta_discoverer_job"
    )

    # Job 2: The Twitter Discoverer (Scout) - Async
    # Schedule the *synchronous wrapper*
    scheduler.add_job(
        run_twitter_job, "interval", minutes=10, id="twitter_discoverer_job"
    )

    # Job 3: The Worker (Factory) - Sync
    scheduler.add_job(worker.run_once, "interval", minutes=20, id="worker_job")

    # Job 4: The Janitor (Cleanup) - Sync
    scheduler.add_job(
        cleanup_stuck_jobs_and_temp_files, "interval", hours=6, id="janitor_job"
    )

    print("=" * 50)
    print("Scheduler is now running.")
    print("  - Insta Discoverer (Scout) runs every 50 minutes.")
    print("  - Twitter Discoverer (Scout) runs every 10 minutes.")
    print("  - Worker (Factory) runs every 20 minutes.")
    print("  - Janitor (Cleanup) runs every 6 hours.")
    print("  - Telegram Bot Listener is active.")
    print("Press Ctrl+C to exit.")
    print("=" * 50)

    # 4. Run the scheduler
    try:
        logger.info("--- Running initial Insta discoverer job on startup... ---")
        scheduler.get_job("insta_discoverer_job").func()

        logger.info("--- Running initial Twitter discoverer job on startup... ---")
        run_twitter_job()

        logger.info("--- Running initial worker job on startup... ---")
        scheduler.get_job("worker_job").func()
        
        logger.info("--- Initial jobs complete. Starting main scheduling loop... ---")

        scheduler.start()

    except (KeyboardInterrupt, SystemExit):
        logger.info("Scheduler stopped by user.")