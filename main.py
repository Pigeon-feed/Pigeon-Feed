import asyncio
import time
import uuid
from src.config import Config, logger
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.executors.pool import ThreadPoolExecutor

# --- Job services (feed is jobs-only; insta/twitter tech-news split out to ../pigeon-news-wip) ---
from src.services.job_maintenance import run_janitor
from src.services.job_discoverer import JobDiscovererService
from src.services.job_worker import JobWorkerService
from src.services.ats_ingester import run_ats_registry_refresh, run_ats_ingest
from src.services.jobspy_ingester import run_jobspy_ingest
from src.services.niche_ingester import run_niche_ingest
from src.services.naukri_browser import run_naukri_ingest
from src.services.workday_ingester import run_workday_registry_refresh, run_workday_ingest
from src.services.wellfound_browser import run_wellfound_ingest

# --- Service Instances & Wrappers ---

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

    # 1. Initialize scheduler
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
        run_janitor,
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

    print("=" * 50)
    print("Worker Service is running.")
    print("  - [Background] Job Discoverer: Every 20 mins")
    print("  - [Foreground] Job Worker:     Continuous Loop (Prefetch & Pace)")
    print("Press Ctrl+C to exit.")
    print("=" * 50)

    # 2. Run initial jobs and start the main loop
    try:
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
