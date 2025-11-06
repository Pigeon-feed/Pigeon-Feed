import asyncio
import threading
from src.config import Config, logger
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.executors.pool import ThreadPoolExecutor

# --- Import your existing services ---
from src.services.insta_discoverer import InstaDiscovererService
from src.services.worker import WorkerService as ContentWorkerService
from src.services.worker import cleanup_stuck_jobs_and_temp_files
from src.services.digester import DigesterService
from src.notifier.bot_listener import main as run_bot_listener_async
from src.services.twitter_discoverer import TwitterDiscovererService

# --- Wrapper functions for async tasks ---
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
    twitter_discoverer = None

def run_twitter_job():
    """Wrapper to run the async Twitter discoverer job."""
    if twitter_discoverer:
        try:
            logger.info("--- 🐦 Starting Twitter discoverer job... ---")
            asyncio.run(twitter_discoverer.run_once())
            logger.info("--- 🐦 Twitter discoverer job complete. ---")
        except Exception as e:
            logger.error(f"Twitter discoverer job failed: {e}", exc_info=True)
    else:
        logger.error("Twitter discoverer is not initialized. Skipping job.")

# --- DUMMY Placeholder functions for Job Alerter ---
# TODO: Replace these with your real service instances and .run_once methods
def dummy_job_discoverer_run_once():
    logger.info("--- 💼 Running DUMMY Job Discoverer (Priority 10) ---")
    # Your JobDiscovererService().run_once() will go here
    pass

def dummy_job_worker_run_once():
    logger.info("--- 🛠️ Running DUMMY Job Worker (Priority 9) ---")
    # Your JobWorkerService().run_once() will go here
    pass
# --- End of DUMMY functions ---


if __name__ == "__main__":
    # 1. Validate config first
    logger.info("Validating configuration...")
    Config.validate()
    logger.info("Configuration valid.")

    # Start the Telegram bot listener in a background thread
    logger.info("Starting Telegram bot listener in a background thread...")
    bot_thread = threading.Thread(target=bot_listener_wrapper)
    bot_thread.daemon = True
    bot_thread.start()
    logger.info("Telegram bot listener is running.")

    # 2. Instantiate (synchronous) services
    logger.info("Initializing services...")
    insta_discoverer = InstaDiscovererService()
    content_worker = ContentWorkerService() # <-- Using the renamed service
    digester = DigesterService()

    # 3. Initialize scheduler with Thread Pool and Priorities
    
    # Use 3 threads so lightweight jobs aren't blocked by one
    executors = {
        'default': ThreadPoolExecutor(max_workers=3)
    }
    
    scheduler = BlockingScheduler(executors=executors)
    logger.info("🚀 Starting the Content Processing Scheduler (3 threads, priority mode).")

    # PRIORITY 10: Job Alerts (Dummy) - Most time-sensitive
    scheduler.add_job(
        dummy_job_discoverer_run_once, "interval", minutes=10, id="job_discoverer_job", priority=10
    )

    # PRIORITY 8: Twitter Discoverer (Fast, high-frequency)
    scheduler.add_job(
        run_twitter_job, "interval", minutes=20, id="twitter_discoverer_job", priority=8
    )

    # PRIORITY 5: Insta Discoverer (Medium priority)
    scheduler.add_job(
        insta_discoverer.run_once, "interval", minutes=50, id="insta_discoverer_job", priority=5
    )
    
    # PRIORITY 3: Daily Digester (Medium-low, runs once)
    scheduler.add_job(
        digester.run_daily_digest, 
        "cron", 
        hour=8, 
        minute=0, 
        id="digester_job",
        priority=3
    )
    
    # PRIORITY 1: Content Worker (Slowest, most resource-intensive)
    scheduler.add_job(
        content_worker.run_once, "interval", minutes=20, id="worker_job", priority=1
    )

    # PRIORITY 0: Janitor (Least important)
    scheduler.add_job(
        cleanup_stuck_jobs_and_temp_files, "interval", hours=24, id="janitor_job", priority=0
    )


    print("=" * 50)
    print("Scheduler is now running in Priority Mode (3 Threads).")
    print("  - Job Discoverer (P:10) runs every 10 minutes.")
    print("  - Job Worker (P:9) runs every 5 minutes.")
    print("  - Twitter Discoverer (P:8) runs every 10 minutes.")
    print("  - Insta Discoverer (P:5) runs every 50 minutes.")
    print("  - Content Worker (P:1) runs every 20 minutes.")
    print("  - Digester (P:3) runs every day at 08:00.")
    print("  - Janitor (P:0) runs every 24 hours.")
    print("  - Telegram Bot Listener is active.")
    print("Press Ctrl+C to exit.")
    print("=" * 50)

    # 4. Run the scheduler
    try:
        # Run initial jobs (you can choose to run them all or just some)
        logger.info("--- Running initial Job discoverer job on startup... ---")
        dummy_job_discoverer_run_once()
        
        logger.info("--- Running initial Twitter discoverer job on startup... ---")
        run_twitter_job()

        logger.info("--- Running initial Insta discoverer job on startup... ---")
        scheduler.get_job("insta_discoverer_job").func()

        logger.info("--- Running initial worker job on startup... ---")
        scheduler.get_job("worker_job").func()
        
        logger.info("--- Running initial digest job on startup... ---")
        scheduler.get_job("digester_job").func()
        
        logger.info("--- Initial jobs complete. Starting main scheduling loop... ---")

        scheduler.start()

    except (KeyboardInterrupt, SystemExit):
        logger.info("Scheduler stopped by user.")