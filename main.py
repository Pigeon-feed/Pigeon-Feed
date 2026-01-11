import asyncio
import time
import uuid
from src.config import Config, logger
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.executors.pool import ThreadPoolExecutor

# --- Import your existing services ---
# from src.services.insta_discoverer import InstaDiscovererService
# from src.services.worker import WorkerService as ContentWorkerService
from src.services.worker import cleanup_stuck_jobs_and_temp_files
# from src.summarizers.digester import DigesterService
# from src.services.twitter_discoverer import TwitterDiscovererService
from src.services.job_discoverer import JobDiscovererService
from src.services.job_worker import JobWorkerService
# --- Service Instances & Wrappers ---

# try:
#     twitter_discoverer = TwitterDiscovererService()
# except Exception as e:
#     logger.exception("Failed to initialize TwitterDiscovererService", extra={
#         "service": "TwitterDiscovererService",
#         "event_category": "initialization"
#     })
#     twitter_discoverer = None

# Make the wrapper async
# async def run_twitter_job():
#     """Wrapper to run the async Twitter discoverer job."""
#     if twitter_discoverer:
#         start_time = time.time()
#         try:
#             logger.info("Twitter discoverer job started", extra={
#                 "service": "TwitterDiscovererService",
#                 "pipeline_stage": "discovery",
#                 "event_category": "job_lifecycle"
#             })
#             await twitter_discoverer.run_once()
#             duration_ms = (time.time() - start_time) * 1000
#             logger.info("Twitter discoverer job completed", extra={
#                 "service": "TwitterDiscovererService",
#                 "pipeline_stage": "discovery",
#                 "duration_ms": duration_ms,
#                 "status": "success",
#                 "event_category": "job_lifecycle"
#             })
#         except Exception as e:
#             duration_ms = (time.time() - start_time) * 1000
#             logger.exception("Twitter discoverer job failed", extra={
#                 "service": "TwitterDiscovererService",
#                 "pipeline_stage": "discovery",
#                 "duration_ms": duration_ms,
#                 "status": "failed",
#                 "event_category": "job_lifecycle"
#             })
#     else:
#         logger.error("Twitter discoverer not initialized", extra={
#             "service": "TwitterDiscovererService",
#             "event_category": "initialization",
#             "status": "failed"
#         })

try:
    job_discoverer = JobDiscovererService()
except Exception as e:
    logger.exception("Failed to initialize JobDiscovererService", extra={
        "service": "JobDiscovererService",
        "event_category": "initialization"
    })
    job_discoverer = None

async def run_job_discoverer():
    """Wrapper to run the async job discoverer."""
    if job_discoverer:
        start_time = time.time()
        try:
            batch_run_id = str(uuid.uuid4())[:8]
            logger.info("Job discoverer job started", extra={
                "service": "JobDiscovererService",
                "pipeline_stage": "discovery",
                "event_category": "job_lifecycle",
                "batch_run_id": batch_run_id,
            })
            await job_discoverer.run_once(batch_run_id=batch_run_id)
            duration_ms = (time.time() - start_time) * 1000
            logger.info("Job discoverer job completed", extra={
                "service": "JobDiscovererService",
                "pipeline_stage": "discovery",
                "duration_ms": duration_ms,
                "status": "success",
                "batch_run_id": batch_run_id,
                "event_category": "job_lifecycle"
            })
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Job discoverer job failed", extra={
                "service": "JobDiscovererService",
                "pipeline_stage": "discovery",
                "duration_ms": duration_ms,
                "status": "failed",
                "batch_run_id": batch_run_id,
                "event_category": "job_lifecycle"
            })
    else:
        logger.error("Job discoverer not initialized", extra={
            "service": "JobDiscovererService",
            "event_category": "initialization",
            "status": "failed"
        })
        
async def run_job_worker():
    """Wrapper to run the async job worker."""
    start_time = time.time()
    try:
        batch_run_id = str(uuid.uuid4())[:8]
        logger.info("Job worker job started", extra={
            "service": "JobWorkerService",
            "pipeline_stage": "processing",
            "event_category": "job_lifecycle",
            "batch_run_id": batch_run_id,
        })
        async with JobWorkerService() as worker:
            await worker.run_batch_once(batch_run_id=batch_run_id)
        duration_ms = (time.time() - start_time) * 1000
        logger.info("Job worker job completed", extra={
            "service": "JobWorkerService",
            "pipeline_stage": "processing",
            "duration_ms": duration_ms,
            "status": "success",
            "batch_run_id": batch_run_id,
            "event_category": "job_lifecycle"
        })
    except Exception as e:
        duration_ms = (time.time() - start_time) * 1000
        logger.exception("Job worker job failed", extra={
            "service": "JobWorkerService",
            "pipeline_stage": "processing",
            "duration_ms": duration_ms,
            "status": "failed",
            "batch_run_id": batch_run_id,
            "event_category": "job_lifecycle"
        })


# Create an async main function to hold all logic
async def main():
    
    logger.info("Configuration validation started", extra={
        "event_category": "initialization"
    })
    Config.validate()
    logger.info("Configuration validation successful", extra={
        "event_category": "initialization",
        "status": "success"
    })

    # 1. Instantiate (synchronous) services
    # These are your blocking services
    logger.info("Services initialization started", extra={
        "event_category": "initialization"
    })
    # insta_discoverer = InstaDiscovererService()
    # content_worker = ContentWorkerService()
    # digester = DigesterService()

    # 2. Initialize scheduler
    # Create a thread pool for all SYNC (blocking) jobs
    executors = {
        'blocking_pool': ThreadPoolExecutor(max_workers=3) 
    }
    
    # Initialize the scheduler.
    # We DON'T set a default executor, so the default is AsyncIOExecutor.
    # This is what will run your async jobs correctly.
    scheduler = AsyncIOScheduler(executors=executors)
    logger.info("Scheduler initialized", extra={
        "event_category": "initialization",
        "status": "success"
    })
    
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
        minutes=5,
        id="job_worker",
    )

    # scheduler.add_job(
    #     run_twitter_job,
    #     trigger="interval",
    #     minutes=30,
    #     id="twitter_discoverer_job",
    # )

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
    
    # scheduler.add_job(
    #     digester.run_daily_digest,
    #     trigger="interval",
    #     hours=8,
    #     id="digester_job",
    #     executor='blocking_pool'  # <-- Run in thread pool
    # )
    
    # scheduler.add_job(
    #     content_worker.run_once,
    #     trigger="interval",
    #     minutes=20,
    #     id="worker_job",
    #     executor='blocking_pool'  # <-- Run in thread pool
    # )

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
        logger.info("Initial sync jobs started", extra={
            "event_category": "initialization"
        })
        # await asyncio.to_thread(insta_discoverer.run_once)
        
        # await asyncio.to_thread(content_worker.run_once)
        
        # await asyncio.to_thread(digester.run_daily_digest)
        
        # logger.info("Initial sync jobs completed", extra={
        #     "event_category": "initialization",
        #     "status": "success"
        # })
        
        # Run initial async jobs (this was already correct)
        # logger.info("Initial Twitter discoverer job started", extra={
        #     "service": "TwitterDiscovererService",
        #     "event_category": "initialization"
        # })
        # await run_twitter_job()
        
        logger.info("Initial Job discoverer job started", extra={
            "service": "JobDiscovererService",
            "event_category": "initialization"
        })
        await run_job_discoverer()

        logger.info("Initial Job worker job started", extra={
            "service": "JobWorkerService",
            "event_category": "initialization"
        })
        await run_job_worker()

        logger.info("All initial jobs completed, scheduler starting", extra={
            "event_category": "initialization",
            "status": "success"
        })
        
        # Start the scheduler
        scheduler.start()
        
        # Keep the script alive forever
        await asyncio.Event().wait()

    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutdown signal received", extra={
            "event_category": "shutdown"
        })
        # Shut down the scheduler gracefully
        scheduler.shutdown()
        logger.info("Scheduler shut down completed", extra={
            "event_category": "shutdown",
            "status": "success"
        })
    except Exception as e:
        logger.exception("Unhandled exception in main", extra={
            "event_category": "error"
        })
        scheduler.shutdown()


# --- Main execution ---
if __name__ == "__main__":
    asyncio.run(main())