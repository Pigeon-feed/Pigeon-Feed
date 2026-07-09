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
from src.services.ats_ingester import run_ats_registry_refresh, run_ats_ingest
from src.services.jobspy_ingester import run_jobspy_ingest
from src.services.niche_ingester import run_niche_ingest
from src.services.naukri_browser import run_naukri_ingest
from src.services.workday_ingester import run_workday_registry_refresh, run_workday_ingest
from src.services.wellfound_browser import run_wellfound_ingest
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
    if job_discoverer:
        batch_run_id = str(uuid.uuid4())[:8]
        logger.info("Scheduled job discoverer started", extra={
            "service": "JobDiscovererService",
            "batch_run_id": batch_run_id
        })
        try:
            await job_discoverer.run_once(batch_run_id)
        except Exception as e:
            logger.exception("Scheduled job discoverer failed", extra={
                "batch_run_id": batch_run_id
            })
        
# --- Updated Job Worker: Continuous Loop ---
async def run_continuous_worker_loop():
    """
    The Infinite Processor.
    Runs continuously, pauses only when DB is empty.
    Replaces the 'run_job_worker' scheduled task.
    """
    logger.info("Starting Continuous Worker Loop...", extra={"service": "JobWorkerService", "event_category": "initialization"})
    worker_service = None
    try:
        worker_service = JobWorkerService()
        while True:
            processed_count = await worker_service.run_continuous_cycle()
            if processed_count == 0:
                logger.info("Queue empty. Sleeping for 120 seconds...", extra={"service": "JobWorkerService", "status": "idle"})
                await asyncio.sleep(120)
            else:
                await asyncio.sleep(1)
    except asyncio.CancelledError:
        logger.info("Worker loop cancelled.")
    except Exception as e:
        logger.exception("Critical crash in Main Worker Loop", extra={"service": "JobWorkerService"})
        await asyncio.sleep(10)
    finally:
        if worker_service:
            pass

# --- Main execution ---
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
    executors = {
        'blocking_pool': ThreadPoolExecutor(max_workers=3) 
    }
    scheduler = AsyncIOScheduler(executors=executors)
    logger.info("Scheduler initialized", extra={
        "event_category": "initialization",
        "status": "success"
    })
    

    # --- HIGH-PRIORITY ASYNC JOBS ---
    scheduler.add_job(
        run_job_discoverer,
        trigger="interval", 
        minutes=20, 
        id="job_discoverer",
    )

    # --- LOW-PRIORITY SYNC (BLOCKING) JOBS ---
    scheduler.add_job(
        cleanup_stuck_jobs_and_temp_files,
        trigger="interval",
        hours=24,
        id="janitor_job",
        executor='blocking_pool'  # <-- Run in thread pool
    )

    # --- ATS Ingester (direct-from-careers supply). Only scheduled if enabled. ---
    # Two cadences: registry refresh is expensive + boards change slowly (every 2
    # weeks); job ingest is cheap + jobs change fast (every 6h).
    if Config.ATS_INGESTER_ENABLED:
        scheduler.add_job(
            run_ats_registry_refresh,
            trigger="interval",
            days=14,
            id="ats_registry_refresh_job",
            executor='blocking_pool'
        )
        scheduler.add_job(
            run_ats_ingest,
            trigger="interval",
            hours=3,
            id="ats_ingest_job",
            executor='blocking_pool'
        )
        logger.info("ATS ingester scheduled (registry every 14d, ingest every 6h)",
                    extra={"event_category": "initialization", "ats_deliver": Config.ATS_DELIVER,
                           "enum_cap": Config.ATS_ENUM_CAP})

    # --- JobSpy Ingester (T1 volume: Indeed/Naukri/LinkedIn India). Gated. ---
    if Config.JOBSPY_ENABLED:
        scheduler.add_job(
            run_jobspy_ingest,
            trigger="interval",
            hours=1,
            id="jobspy_ingest_job",
            executor='blocking_pool'
        )
        logger.info("JobSpy ingester scheduled (every 1h)", extra={"event_category": "initialization",
                    "jobspy_deliver": Config.JOBSPY_DELIVER, "proxies": bool(Config.JOBSPY_PROXIES)})

    # --- Niche India sources (Unstop/Cutshort/Internshala). Gated. ---
    if Config.NICHE_ENABLED:
        scheduler.add_job(
            run_niche_ingest,
            trigger="interval",
            hours=2,
            id="niche_ingest_job",
            executor='blocking_pool'
        )
        logger.info("Niche ingester scheduled (every 2h)", extra={"event_category": "initialization",
                    "niche_deliver": Config.NICHE_DELIVER})

    # --- Naukri browser fetcher (HEADED Chromium via xvfb). Gated. ---
    if Config.NAUKRI_ENABLED:
        scheduler.add_job(
            run_naukri_ingest,
            trigger="interval",
            hours=3,
            id="naukri_ingest_job",
            executor='blocking_pool'
        )
        logger.info("Naukri browser scheduled (every 3h)", extra={"event_category": "initialization",
                    "naukri_deliver": Config.NAUKRI_DELIVER})

    # --- Workday (MNC/GCC via wday/cxs). Registry 14d, ingest 8h. Gated. ---
    if Config.WORKDAY_ENABLED:
        scheduler.add_job(run_workday_registry_refresh, trigger="interval", days=14,
                          id="workday_registry_job", executor='blocking_pool')
        scheduler.add_job(run_workday_ingest, trigger="interval", hours=4,
                          id="workday_ingest_job", executor='blocking_pool')
        logger.info("Workday scheduled (registry 14d, ingest 8h)", extra={"event_category": "initialization",
                    "workday_deliver": Config.WORKDAY_DELIVER})

    # --- Wellfound (startup jobs, HEADED browser via xvfb). Gated. ---
    if Config.WELLFOUND_ENABLED:
        scheduler.add_job(run_wellfound_ingest, trigger="interval", hours=3,
                          id="wellfound_ingest_job", executor='blocking_pool')
        logger.info("Wellfound scheduled (every 3h)", extra={"event_category": "initialization",
                    "wellfound_deliver": Config.WELLFOUND_DELIVER})

    # scheduler.add_job(
    #     run_twitter_job,
    #     trigger="interval",
    #     minutes=30,
    #     id="twitter_discoverer_job",
    # )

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


    print("=" * 50)
    print("Worker Service is running.")
    print("  - [Background] Job Discoverer: Every 20 mins")
    print("  - [Foreground] Job Worker:     Continuous Loop (Prefetch & Pace)")
    print("Press Ctrl+C to exit.")
    print("=" * 50)

    # 4. Run initial jobs and start the main loop
    try:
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

        logger.info("All initial jobs completed, scheduler starting", extra={
            "event_category": "initialization",
            "status": "success"
        })
        
        # Start the scheduler
        scheduler.start()
        
        # Start the continuous worker loop (blocks forever)
        await run_continuous_worker_loop()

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


if __name__ == "__main__":
    asyncio.run(main())