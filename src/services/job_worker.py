import asyncio
from typing import Any, Dict, Optional
import aiohttp
import time
import re

from src.database.db import Database
from src.database.vector_store import VectorStore, VectorStoreError
from src.database.schemas import JobSchema
from src.config import logger, Config

from src.fetchers.inner_text import Fetcher
from src.extractors.jina_filter import Filter
from src.extractors.ai_job_extraction import Extractor


INDIAN_LOCATIONS = [
    # Tier 1 Tech Hubs
    "Bangalore", "Bengaluru", "Hyderabad", "Secunderabad", "Pune", "Mumbai", 
    "Delhi", "New Delhi", "Gurgaon", "Gurugram", "Noida", "Chennai", "Kolkata",
    
    # Tier 2 & Emerging Hubs
    "Ahmedabad", "Surat", "Vadodara", "Jaipur", "Indore", "Chandigarh", 
    "Coimbatore", "Kochi", "Cochin", "Thiruvananthapuram", "Trivandrum", 
    "Visakhapatnam", "Vizag", "Nagpur", "Lucknow", "Bhubaneswar", "Bhopal", "Patna",
    
    # States/Regions (Often used in job titles like "Remote - Maharashtra")
    "Maharashtra", "Telangana", "Karnataka", "Tamil Nadu", "Andhra Pradesh", 
    "Uttar Pradesh", "Gujarat", "Rajasthan", "Kerala", "West Bengal", "Haryana", 
    "Punjab", "Madhya Pradesh", "Bihar", "Odisha", "Assam", "Goa", 
    "India", "Remote"
]
# --- IMPORT BOT API CLIENT FOR ALERTS ---
try:
    from src.notifier.bot_api_client import BotApiClient
except ImportError:
    logger.warning("Could not import BotApiClient. Critical alerts disabled.")

    class BotApiClient:
        def send_all_api_keys_exhausted_alert(self):
            return False

        def send_groq_api_key_failed_alert(self):
            return False


# Process up to 20 jobs per run (one batch)
WORKER_BATCH_SIZE = 20
# Jina free tier: 20 RPM → wait 3s per request minimum
JINA_MIN_INTERVAL = 3.0 # seconds


class JobWorkerService:
    """
    Asynchronous job posting processor.

    This is an ASYNC worker called from the scheduler's main event loop.
    Runs every 10 minutes to process pending job postings.
    """

    def __init__(self):
        """Initialize the job worker with all required services."""
        self.db = Database()

        # Initialize vector store with startup health check
        try:
            self.vector_store = VectorStore()
            if not self.vector_store.health_check():
                logger.warning("VectorStore health check failed on startup", extra={"service": "JobWorkerService", "event_category": "initialization", "status": "degraded"})
        except Exception as e:
            logger.exception("Failed to initialize VectorStore", extra={"service": "JobWorkerService", "event_category": "initialization", "error_type": type(e).__name__, "error_details": str(e)})
            self.vector_store = None

        self.bot_service_url = Config.BOT_SERVICE_URL
        self.bot_api_key = Config.WORKER_API_KEY
        self.bot_api_headers = {
            "User-Agent": "PigeonBot-AI-Worker/1.0",
            "Authorization": f"Bearer {self.bot_api_key}",
        }
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": "PigeonBot-AI-Worker/1.0"}
        )

        # --- Initialize decoupled services ---
        self.fetcher = Fetcher(self.session)
        self.filter = Filter()
        self.extractor = Extractor()

        logger.info("✅ JobWorkerService initialized.")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.session.close()
        logger.info("HTTP session closed", extra={"service": "JobWorkerService", "event_category": "lifecycle", "pipeline_stage": "shutdown"})
        if self.vector_store:
            self.vector_store.close()

    async def send_job_alert_to_bot(self, alert_payload: Dict[str, Any], job_id: Optional[str] = None) -> None:
        """
        Sends structured job alert to Telegram Bot Service API.
        """
        if not self.bot_service_url:
            logger.warning("BOT_SERVICE_URL not configured; cannot send job alert", extra={"service": "JobWorkerService", "event_category": "notification", "job_id": job_id, "status": "skipped"})
            return

        alert_endpoint = f"{self.bot_service_url}/api/v1/job-alert"

        try:
            async with self.session.post(
                alert_endpoint,
                json=alert_payload,
                headers=self.bot_api_headers,
                timeout=15,
            ) as response:
                if response.status == 200:
                    logger.info("Job alert sent to Bot Service", extra={"service": "JobWorkerService", "event_category": "notification", "alert_id": alert_payload.get("id"), "status": "sent", "job_id": job_id})
                else:
                    text = await response.text()
                    logger.error("Bot Service API failed", extra={"service": "JobWorkerService", "event_category": "notification", "status_code": response.status, "response_text": text, "job_id": job_id})
        except Exception as e:
            # This should NOT stop the worker loop
            logger.exception("Error sending job alert to Bot Service", extra={"service": "JobWorkerService", "event_category": "notification", "error_type": type(e).__name__, "error_details": str(e), "job_id": job_id})

    def _ensure_string_salary_range(self, salary, job_id: Optional[str] = None):
        # If salary is a dict/object, convert to string
        if isinstance(salary, dict):
            min_val = salary.get("min")
            max_val = salary.get("max")
            if min_val is not None and max_val is not None:
                return f"{min_val} - {max_val}"
            elif min_val is not None:
                return str(min_val)
            elif max_val is not None:
                return str(max_val)
            else:
                return "null"
        return str(salary) if salary is not None else "null"

    async def _store_job_embedding(self, job_id: str, text: str, metadata: dict) -> bool:
        """
        Store job embedding to vector database asynchronously.
        """
        if not self.vector_store:
            logger.error("VectorStore not initialized. Cannot store embedding.", extra={"service": "JobWorkerService", "event_category": "vector_storage"})
            return False

        try:
            logger.debug("Storing embedding for job", extra={"service": "JobWorkerService", "event_category": "vector_storage", "job_id": job_id})
            success = await asyncio.to_thread(
                self.vector_store.store_processed_data,
                post_id=job_id,
                text=text,
                metadata=metadata,
            )

            if success:
                logger.info("Vector embedding stored", extra={"service": "JobWorkerService", "event_category": "vector_storage", "job_id": job_id, "status": "success"})
            else:
                logger.warning("Vector storage returned False", extra={"service": "JobWorkerService", "event_category": "vector_storage", "job_id": job_id, "status": "no_output"})

            return success

        except VectorStoreError as e:
            logger.error("Vector storage failed for job", extra={"service": "JobWorkerService", "event_category": "vector_storage", "job_id": job_id, "error_type": type(e).__name__, "error_details": str(e)},)
            return False
        except Exception as e:
            logger.exception("Unexpected error storing vector for job", extra={"service": "JobWorkerService", "event_category": "vector_storage", "job_id": job_id, "error_type": type(e).__name__, "error_details": str(e)})
            return False

    async def process_one_job(self, job: JobSchema, job_id: str, batch_run_id: Optional[str] = None) -> None:
        """
        Runs the full Jina → AI → DB → Vector → Bot pipeline for one job.
        """
        try:
            logger.info("Processing job started", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job_id, "title": job.title, "batch_run_id": batch_run_id})

            # --- Handle Wellfound jobs (no scraping/fetching needed) ---
            if job.source and job.source.lower() == "wellfound":
                logger.info("Processing Wellfound job (fast-path)", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job_id, "source": job.source, "batch_run_id": batch_run_id})
                self.db.update_job_status(job_id, "processed")
                parsed_data = self.fetcher.parse_wellfound_job(job)
                update_data = {
                    "company": parsed_data["extracted_company"],
                    "location": parsed_data["extracted_location"],
                    "job_type": "",
                    "status": "processed",
                    "job_summary": "",
                    "experience_required": parsed_data["experience_level"],
                    "salary_range": "",
                    "tech_stack_must_have": [],
                    "tech_stack_good_to_have": [],
                }
                self.db.update_job_details(job_id, update_data)
                alert_payload = {
                    "id": job_id,
                    "title": parsed_data["clean_title"],
                    "job_url": job.job_url,
                    "company": parsed_data["extracted_company"],
                    "category": job.category,
                    "location": parsed_data["extracted_location"],
                    "job_type": "", 
                    "experience_required": parsed_data["experience_level"],
                    "salary_range": "",
                    "job_summary": "",
                    "tech_stack_must_have": [],
                    "tech_stack_good_to_have": [],
                }
                await self.send_job_alert_to_bot(alert_payload, job_id=job_id)
                return

            # --- Select fetch method based on job.source ---
            fetch_method = None
            source_key = (job.source or "default").lower()
            if source_key in ["icims", "indeed"]:
                fetch_method = self.fetcher.get_icims_indeed_content
            else:
                fetch_method = self.fetcher.get_jina_content

            # --- Fetch job content ---
            text_content = await fetch_method(job.job_url, job_id=job_id)
            if not text_content:
                logger.warning("Failed to get job content", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job_id, "status": "failed_to_fetch", "batch_run_id": batch_run_id})
                self.db.update_job_status(job_id, "failed")
                return

            # --- Filter and extract ---
            filtered_text = self.filter.filter_text(text_content, platform=source_key, job_id=job_id)
            extracted_data = await self.extractor.extract_details_with_ai(filtered_text, job_id=job_id)

            if not extracted_data:
                logger.warning("Failed to extract AI data", extra={"service": "JobWorkerService", "event_category": "ai_extraction", "job_id": job_id, "status": "failed", "batch_run_id": batch_run_id})
                self.db.update_job_status(job_id, "failed")
                return

            company = extracted_data.get("company_name") or job.company
            location = extracted_data.get("location")
            job_type = extracted_data.get("job_type")
            exp = extracted_data.get("experience_required")
            salary = self._ensure_string_salary_range(extracted_data.get("salary_range"), job_id=job_id)
            job_summary = extracted_data.get("job_summary")
            must_have_list = extracted_data.get("tech_stack_must_have") or []
            good_to_have_list = extracted_data.get("tech_stack_good_to_have") or []

            update_data = {
                "company": company,
                "location": location,
                "job_type": job_type,
                "status": "processed",
                "job_summary": job_summary,
                "experience_required": exp,
                "salary_range": salary,
                "tech_stack_must_have": must_have_list,
                "tech_stack_good_to_have": good_to_have_list,
            }

            self.db.update_job_details(job_id, update_data)

            vector_payload = {
                "job_url": job.job_url,
                "source": job.source,
                "category": job.category,
                "published_time": job.published_time.isoformat(),
                "company": update_data["company"],
                "location": update_data["location"],
                "job_type": update_data["job_type"],
                "experience_required": update_data["experience_required"],
                "salary_range": update_data["salary_range"],
                "tech_stack_must_have": update_data["tech_stack_must_have"],
                "tech_stack_good_to_have": update_data["tech_stack_good_to_have"],
            }

            vector_success = await self._store_job_embedding(
                job_id=job_id, text=text_content, metadata=vector_payload
            )

            if not vector_success:
                logger.warning("Vector storage failed but continuing with alert send", extra={"service": "JobWorkerService", "event_category": "vector_storage", "job_id": job_id})

            logger.info("Job processed", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job_id, "vector_success": bool(vector_success), "status": "processed", "batch_run_id": batch_run_id})

            alert_payload = {
                "id": job_id,
                "title": job.title,
                "job_url": job.job_url,
                "company": update_data["company"],
                "category": job.category,
                "location": update_data["location"],
                "job_type": update_data["job_type"],
                "experience_required": update_data["experience_required"],
                "salary_range": update_data["salary_range"],
                "job_summary": update_data["job_summary"],
                "tech_stack_must_have": must_have_list,
                "tech_stack_good_to_have": good_to_have_list,
            }

            logger.info("Alert payload prepared", extra={"service": "JobWorkerService", "event_category": "notification", "job_id": job_id, "alert_id": alert_payload.get("id"), "batch_run_id": batch_run_id})
            await self.send_job_alert_to_bot(alert_payload, job_id=job_id)

        except Exception as e:
            logger.exception("Unhandled error processing job", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": getattr(job, "id", None) or job_id, "error_type": type(e).__name__, "error_details": str(e), "batch_run_id": batch_run_id})
            self.db.update_job_status(job_id, "failed")

    async def run_batch_once(self, batch_run_id: Optional[str] = None) -> None:
        """
        Main worker logic using "Locker-Processor Loop".
        Now also retries failed jobs from the last hour first.
        """
        logger.info("Job processor batch started", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "pipeline_stage": "batch_start", "batch_run_id": batch_run_id})
        jobs_processed = 0
        try:
            # --- Retry failed jobs from last hour first ---
            failed_jobs = self.db.get_recent_failed_jobs(max_count=WORKER_BATCH_SIZE, within_hours=[1, 2])
            failed_count = len(failed_jobs)
            failed_retry_failed = False

            for i, job in enumerate(failed_jobs):
                start_time = time.time()
                logger.info("Retrying failed job", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "current_slot": i + 1, "batch_size": WORKER_BATCH_SIZE, "job_id": job.id, "batch_run_id": batch_run_id})
                await self.process_one_job(job, job_id=str(job.id), batch_run_id=batch_run_id)
                jobs_processed += 1

                # Check if job is still failed after processing
                refreshed = self.db.jobs.find_one({"_id": job.id})
                if refreshed and refreshed.get("status") == "failed":
                    logger.warning("Job failed again on retry, skipping remaining failed jobs", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job.id, "batch_run_id": batch_run_id})
                    failed_retry_failed = True
                    break

                end_time = time.time()
                elapsed_time = end_time - start_time
                if elapsed_time < JINA_MIN_INTERVAL:
                    sleep_needed = JINA_MIN_INTERVAL - elapsed_time
                    logger.info("Processed faster than minimum interval; sleeping for safety", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_elapsed_s": elapsed_time, "sleep_s": sleep_needed, "batch_run_id": batch_run_id})
                    await asyncio.sleep(sleep_needed)
                else:
                    logger.info("Processed without additional sleep", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_elapsed_s": elapsed_time, "batch_run_id": batch_run_id})

            # If a failed job failed again, skip the rest of failed jobs and fill with pending jobs
            slots_left = WORKER_BATCH_SIZE - jobs_processed
            for i in range(slots_left):
                start_time = time.time()
                logger.info("Batch capacity", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "current_slot": jobs_processed + 1, "batch_size": WORKER_BATCH_SIZE, "batch_run_id": batch_run_id})
                job = self.db.get_and_lock_pending_job()
                if not job:
                    logger.info("No more pending jobs. Batch complete", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "jobs_processed": jobs_processed, "batch_run_id": batch_run_id})
                    break

                await self.process_one_job(job, job_id=str(job.id), batch_run_id=batch_run_id)
                jobs_processed += 1

                end_time = time.time()
                elapsed_time = end_time - start_time
                if elapsed_time < JINA_MIN_INTERVAL:
                    sleep_needed = JINA_MIN_INTERVAL - elapsed_time
                    logger.info("Processed faster than minimum interval; sleeping for safety", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_elapsed_s": elapsed_time, "sleep_s": sleep_needed, "batch_run_id": batch_run_id})
                    await asyncio.sleep(sleep_needed)
                else:
                    logger.info("Processed without additional sleep", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_elapsed_s": elapsed_time, "batch_run_id": batch_run_id})

            logger.info("Job processor batch complete", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "jobs_processed": jobs_processed, "status": "completed", "batch_run_id": batch_run_id})

        except Exception as e:
            logger.exception("Unhandled critical error in worker batch", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "error_type": type(e).__name__, "error_details": str(e), "batch_run_id": batch_run_id})
        finally:
            logger.info("Job processor run finished", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "pipeline_stage": "batch_end", "jobs_processed": jobs_processed, "batch_run_id": batch_run_id})


async def main():
    """Main function to run the service in a continuous loop."""
    sleep_duration = 60 * 5  # 5 minutes
    while True:
        try:
            async with JobWorkerService() as service:
                await service.run_batch_once()
        except Exception as e:
            logger.error(f"Unexpected error in main loop: {e}", exc_info=True)

        logger.info("Worker main loop sleeping", extra={"service": "JobWorkerService", "event_category": "lifecycle", "sleep_seconds": sleep_duration})
        await asyncio.sleep(sleep_duration)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("AI job_worker service stopped by user", extra={"service": "JobWorkerService", "event_category": "lifecycle", "status": "stopped_by_user"})
