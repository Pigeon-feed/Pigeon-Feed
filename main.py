import asyncio
import logging
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.executors.pool import ThreadPoolExecutor

from src.config import Config
from src.logging_config import setup_logging

# Import your existing services
from src.services.insta_discoverer import InstaDiscovererService
from src.services.worker import WorkerService as ContentWorkerService
from src.services.worker import cleanup_stuck_jobs_and_temp_files
from src.summarizers.digester import DigesterService
from src.services.twitter_discoverer import TwitterDiscovererService
from src.services.job_discoverer import JobDiscovererService
from src.services.job_worker import JobWorkerService

# 1. Setup Logging
setup_logging()
logger = logging.getLogger(__name__)

# --- Async Wrapper Functions ---

async def run_twitter_job(twitter_service):
    """Wrapper to run the async Twitter discoverer job."""
    if twitter_service:
        try:
            logger.info("--- 🐦 Starting Twitter discoverer job... ---")
            await twitter_service.run_once()
            logger.info("--- 🐦 Twitter discoverer job complete. ---")
        except Exception as e:
            logger.error(f"Twitter discoverer job failed: {e}", exc_info=True)

async def run_job_discoverer(job_service):
    """Wrapper to run the async job discoverer."""
    if job_service:
        try:
            logger.info("--- 🔍 Starting Job discoverer job... ---")
            await job_service.run_once()
            logger.info("--- 🔍 Job discoverer job complete. ---")
        except Exception as e:
            logger.error(f"Job discoverer job failed: {e}", exc_info=True)

async def run_job_worker():
    """Wrapper to run the async job worker using context manager."""
    try:
        logger.info("--- 👷 Starting Job Worker job... ---")
        async with JobWorkerService() as worker:
            await worker.run_batch_once()
        logger.info("--- 👷 Job Worker job complete. ---")
    except Exception as e:
        logger.error(f"Job Worker job failed: {e}", exc_info=True)


async def main():
    logger.info("Validating configuration...")
    Config.validate()
    
    # 2. Instantiate all services inside main
    logger.info("Initializing services...")
    try:
        twitter_discoverer = TwitterDiscovererService()
    except Exception as e:
        logger.error(f"Failed to initialize TwitterDiscoverer: {e}")
        twitter_discoverer = None

    try:
        job_discoverer = JobDiscovererService()
    except Exception as e:
        logger.error(f"Failed to initialize JobDiscoverer: {e}")
        job_discoverer = None

    insta_discoverer = InstaDiscovererService()
    content_worker = ContentWorkerService()
    digester = DigesterService()

    # 3. Initialize scheduler with ThreadPool for sync jobs
    executors = {
        'blocking_pool': ThreadPoolExecutor(max_workers=3) 
    }
    scheduler = AsyncIOScheduler(executors=executors)
    
    # --- 4. Add Jobs ---

    # ASYNC JOBS (Default Executor)
    scheduler.add_job(
        run_job_discoverer,
        trigger="interval",
        minutes=20,
        id="job_discoverer",
        args=[job_discoverer]
    )
    
    scheduler.add_job(
        run_job_worker,
        trigger="interval",
        minutes=5,
        id="job_worker",
    )

    scheduler.add_job(
        run_twitter_job,
        trigger="interval",
        minutes=30,
        id="twitter_discoverer_job",
        args=[twitter_discoverer]
    )

    # SYNC (BLOCKING) JOBS - Offloaded to thread pool
    scheduler.add_job(
        digester.run_daily_digest,
        trigger="interval",
        hours=8,
        id="digester_job",
        executor='blocking_pool'
    )
    
    scheduler.add_job(
        content_worker.run_once,
        trigger="interval",
        minutes=20,
        id="worker_job",
        executor='blocking_pool'
    )

    scheduler.add_job(
        cleanup_stuck_jobs_and_temp_files,
        trigger="interval",
        hours=24,
        id="janitor_job",
        executor='blocking_pool'
    )

    print("=" * 50)
    print("Worker Service Scheduler is now running.")
    print("Press Ctrl+C to exit.")
    print("=" * 50)

    try:
        # 5. Run initial startup tasks
        logger.info("--- Running initial startup tasks... ---")
        
        # Run sync tasks in threads to prevent blocking event loop
        startup_tasks = [
            asyncio.to_thread(content_worker.run_once),
            asyncio.to_thread(digester.run_daily_digest),
            run_twitter_job(twitter_discoverer),
            run_job_discoverer(job_discoverer),
            run_job_worker()
        ]
        await asyncio.gather(*startup_tasks)

        # 6. Start the scheduler
        scheduler.start()
        
        # Keep alive
        await asyncio.Event().wait()

    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutdown requested...")
    finally:
        scheduler.shutdown()
        logger.info("Scheduler shut down.")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
