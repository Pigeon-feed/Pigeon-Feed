import asyncio
from src.config import Config, logger
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.executors.pool import ThreadPoolExecutor

# --- Import your existing services ---
from src.services.insta_discoverer import InstaDiscovererService
from src.services.worker import WorkerService as ContentWorkerService
from src.services.worker import cleanup_stuck_jobs_and_temp_files
from src.summarizers.digester import DigesterService
from src.services.twitter_discoverer import TwitterDiscovererService
from src.services.job_discoverer import JobDiscovererService
from src.services.job_worker import JobWorkerService
# --- Service Instances & Wrappers ---

try:
    twitter_discoverer = TwitterDiscovererService()
except Exception as e:
    logger.critical(f"Failed to initialize TwitterDiscovererService: {e}")
    twitter_discoverer = None

# Make the wrapper async
async def run_twitter_job():
    """Wrapper to run the async Twitter discoverer job."""
    if twitter_discoverer:
        try:
            logger.info("--- 🐦 Starting Twitter discoverer job... ---")
            await twitter_discoverer.run_once()
            logger.info("--- 🐦 Twitter discoverer job complete. ---")
        except Exception as e:
            logger.error(f"Twitter discoverer job failed: {e}", exc_info=True)
    else:
        logger.error("Twitter discoverer is not initialized. Skipping job.")

try:
    job_discoverer = JobDiscovererService()
except Exception as e:
    logger.critical(f"Failed to initialize JobDiscovererService: {e}")
    job_discoverer = None

async def run_job_discoverer():
    """Wrapper to run the async job discoverer."""
    if job_discoverer:
        try:
            logger.info("--- 🔍 Starting Job discoverer job... ---")
            await job_discoverer.run_once()
            logger.info("--- 🔍 Job discoverer job complete. ---")
        except Exception as e:
            logger.error(f"Job discoverer job failed: {e}", exc_info=True)
    else:
        logger.error("Job discoverer is not initialized. Skipping job.")
        
async def run_job_worker():
    """Wrapper to run the async job worker."""
    try:
        logger.info("--- 👷 Starting Job Worker job... ---")
        async with JobWorkerService() as worker:
            await worker.run_batch_once()
        logger.info("--- 👷 Job Worker job complete. ---")
    except Exception as e:
        logger.error(f"Job Worker job failed: {e}", exc_info=True)


# Create an async main function to hold all logic
async def main():
    
    logger.info("Validating configuration...")
    Config.validate()
    logger.info("Configuration valid.")

    # 1. Instantiate (synchronous) services
    # These are your blocking services
    logger.info("Initializing services...")
    insta_discoverer = InstaDiscovererService()
    content_worker = ContentWorkerService()
    digester = DigesterService()

    # 2. Initialize scheduler
    # Create a thread pool for all SYNC (blocking) jobs
    executors = {
        'blocking_pool': ThreadPoolExecutor(max_workers=3) 
    }
    
    # Initialize the scheduler.
    # We DON'T set a default executor, so the default is AsyncIOExecutor.
    # This is what will run your async jobs correctly.
    scheduler = AsyncIOScheduler(executors=executors)
    logger.info("🚀 Starting the Content Processing Scheduler.")
    
    # --- 3. Add Jobs (Corrected) ---

    # --- HIGH-PRIORITY ASYNC JOBS ---
    # These run on the 'default' (AsyncIO) executor.
    # No 'executor' key is specified. This fixes the warning.
    scheduler.add_job(
        run_job_discoverer,
        trigger="interval",
        minutes=20,
        id="job_discoverer",
    )
    
    scheduler.add_job(
        run_job_worker,
        trigger="interval",
        minutes=10,
        id="job_worker",
    )

    scheduler.add_job(
        run_twitter_job,
        trigger="interval",
        minutes=30,
        id="twitter_discoverer_job",
    )

    # --- LOW-PRIORITY SYNC (BLOCKING) JOBS ---
    # These are all offloaded to the 'blocking_pool' so they
    # don't stop your high-priority async jobs from running.
    # scheduler.add_job(
    #     insta_discoverer.run_once,
    #     trigger="interval",
    #     minutes=50,
    #     id="insta_discoverer_job",
    #     executor='blocking_pool'  # <-- Run in thread pool
    # )
    
    scheduler.add_job(
        digester.run_daily_digest,
        trigger="interval",
        hours=8,
        id="digester_job",
        executor='blocking_pool'  # <-- Run in thread pool
    )
    
    scheduler.add_job(
        content_worker.run_once,
        trigger="interval",
        minutes=20,
        id="worker_job",
        executor='blocking_pool'  # <-- Run in thread pool
    )

    scheduler.add_job(
        cleanup_stuck_jobs_and_temp_files,
        trigger="interval",
        hours=24,
        id="janitor_job",
        executor='blocking_pool'  # <-- Run in thread pool
    )

    # --- End of Add Jobs ---

    print("=" * 50)
    print("Worker Service Scheduler is now running.")
    print("  - ASYNC jobs (JobWorker, etc.) run on the main loop for high priority.")
    print("  - SYNC jobs (Insta, Digester, etc.) run in the 'blocking_pool'.")
    print("Press Ctrl+C to exit.")
    print("=" * 50)

    # 4. Run initial jobs and start the main loop
    try:
        # This prevents them from blocking the async startup
        logger.info("--- Running initial SYNC jobs on startup (non-blocking)... ---")
        # await asyncio.to_thread(insta_discoverer.run_once)
        await asyncio.to_thread(content_worker.run_once)
        await asyncio.to_thread(digester.run_daily_digest)
        logger.info("--- Initial SYNC jobs complete. ---")
        
        # Run initial async jobs (this was already correct)
        logger.info("--- Running initial Twitter discoverer job on startup... ---")
        await run_twitter_job()
        
        logger.info("--- Running initial Job discoverer job on startup... ---")
        await run_job_discoverer()

        logger.info("--- Running initial Job worker job on startup... ---")
        await run_job_worker()

        logger.info("--- Initial jobs complete. Starting scheduler... ---")
        
        # Start the scheduler
        scheduler.start()
        
        # Keep the script alive forever
        await asyncio.Event().wait()

    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutdown requested...")
        # Shut down the scheduler gracefully
        scheduler.shutdown()
        logger.info("Scheduler shut down.")
    except Exception as e:
        logger.critical(f"Unhandled exception in main: {e}", exc_info=True)
        scheduler.shutdown()


# --- Main execution ---
if __name__ == "__main__":
    asyncio.run(main())