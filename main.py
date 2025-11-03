import asyncio
import threading
from src.config import Config, logger
from apscheduler.schedulers.blocking import BlockingScheduler
from src.services.insta_discoverer import DiscovererService
from src.services.worker import WorkerService, cleanup_stuck_jobs_and_temp_files
from src.notifier.bot_listener import main as run_bot_listener

from src.database.db import Database
from src.database.schemas import ChannelSchema, KeywordSchema
from src.services.twitter_discoverer import TwitterDiscovererService

if __name__ == "__main__":
    # 1. Validate config first
    logger.info("Validating configuration...")
    Config.validate()
    logger.info("Configuration valid.")

    # # Start the Telegram bot listener in a background thread
    # logger.info("Starting Telegram bot listener in a background thread...")
    # bot_thread = threading.Thread(target=run_bot_listener)
    # bot_thread.daemon = (
    #     True  # This allows the main script to exit even if this thread is running
    # )
    # bot_thread.start()
    # logger.info("Telegram bot listener is running.")

    # # 2. Instantiate services
    # logger.info("Initializing services...")
    # discoverer = DiscovererService()
    # worker = WorkerService()

    # # 3. Initialize scheduler
    # scheduler = BlockingScheduler()
    # logger.info("🚀 Starting the Content Processing Scheduler.")

    # # Job 1: The Discoverer (Scout)
    # scheduler.add_job(discoverer.run_once, "interval", minutes=50, id="discoverer_job")

    # # Job 2: The Worker (Factory)
    # scheduler.add_job(worker.run_once, "interval", minutes=20, id="worker_job")

    # # Job 3: The Janitor (Cleanup)
    # scheduler.add_job(
    #     cleanup_stuck_jobs_and_temp_files, "interval", hours=6, id="janitor_job"
    # )

    # print("=" * 50)
    # print("Scheduler is now running.")
    # print("  - Discoverer (Scout) runs every 50 minutes.")
    # print("  - Worker (Factory) runs every 20 minutes.")
    # print("  - Janitor (Cleanup) runs every 6 hours.")
    # print("  - Telegram Bot Listener is active.")
    # print("Press Ctrl+C to exit.")
    # print("=" * 50)

    # # 4. Run the scheduler
    # try:
    #     logger.info("--- Running initial discoverer job on startup... ---")
    #     scheduler.get_job("discoverer_job").func()
    #     logger.info("--- Running initial worker job on startup... ---")
    #     scheduler.get_job("worker_job").func()
    #     logger.info("--- Initial jobs complete. Starting main scheduling loop... ---")

    #     scheduler.start()

    # except (KeyboardInterrupt, SystemExit):
    #     logger.info("Scheduler stopped by user.")

    
    async def main():

        service = TwitterDiscovererService()
        await service.run_once()

    asyncio.run(main())
