import asyncio
from typing import Any, Dict, Optional
import aiohttp
import time
import re
import uuid
from datetime import datetime

from src.database.db import Database
from src.database.schemas import JobSchema
from src.config import logger, Config

from src.enrichment.content_fetch import Fetcher
from src.enrichment.text_filter import Filter
from src.enrichment.extraction import Extractor
from src.pipeline.ghost import dedup_key
from src.pipeline.normalize import normalize_location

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
    from src.notifier.admin_alerts import BotApiClient
except ImportError:
    logger.warning("Could not import BotApiClient. Critical alerts disabled.")

    class BotApiClient:
        def send_all_api_keys_exhausted_alert(self):
            return False

        def send_groq_api_key_failed_alert(self):
            return False

# Process up to 20 jobs per cycle
WORKER_BATCH_SIZE = 20

# --- JINA RATE LIMITER LOGIC ---
class JinaRateLimiter:
    """
    Manages Jina's 20 RPM limit (1 request every ~3 seconds).
    Global instance ensures checking persists across service restarts.
    """
    def __init__(self, rpm=20):
        # We add a small buffer (19 RPM target) to account for network latency variability
        safe_rpm = rpm - 1 
        self.interval = 60.0 / safe_rpm
        self.last_request_time = 0

    async def wait_for_slot(self):
        now = time.time()
        elapsed = now - self.last_request_time
        wait_needed = self.interval - elapsed
        
        if wait_needed > 0:
            await asyncio.sleep(wait_needed)
        
        self.last_request_time = time.time()

# Global instance to maintain state across different JobWorkerService instantiations
GLOBAL_JINA_LIMITER = JinaRateLimiter(rpm=20)


class JobWorkerService:
    """
    Asynchronous job posting processor.
    Designed for Continuous Loop execution.
    """

    def __init__(self):
        """Initialize the job worker with all required services."""
        self.db = Database()

        # Qdrant + sentence-transformers RETIRED (Phase 2): every job is embedded locally
        # with fastembed into Mongo inline at the processed-flip, so this worker
        # holds no vector store. (vector_store.py + torch/qdrant deps removed with CI/CD.)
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
                    logger.debug("Job alert sent to Bot Service", extra={"service": "JobWorkerService", "event_category": "notification", "alert_id": alert_payload.get("id"), "status": "sent", "job_id": job_id})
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

    @staticmethod
    def _inline_embedding(fields: dict) -> dict:
        """Vector fields for an RSS row, built from its FINAL text. Never raises.

        Returns `{}` on failure rather than a `pending` marker, so the row keeps whatever
        status it already had -- there is no sweep to honour a promise of a retry.
        """
        from src.pipeline.embed import job_embed_text, embed_texts, to_bindata

        text = job_embed_text(fields)
        if not text:
            return {}
        try:
            return {"embedding": to_bindata(embed_texts([text])[0]),
                    "embedding_status": "done"}
        except Exception:
            logger.exception("RSS inline embedding failed; row ships with no vector", extra={
                "event": "embed_inline_failed", "service": "JobWorkerService",
                "event_category": "vector_storage"})
            return {"embedding_status": "failed"}

    async def _store_job_embedding(self, job_id: str, text: str, metadata: dict) -> bool:
        """Retired: the vector is written by `_inline_embedding`, in the same update that flips
        the row to `processed`. No-op kept so the base worker's call sites are safe;
        EnrichmentWorker (the one actually run) also overrides this."""
        return False

    async def process_one_job(self, job: JobSchema, job_id: str, batch_run_id: Optional[str] = None) -> None:
        """
        Runs the full Jina → AI → DB → Vector → Bot pipeline for one job.
        Includes Smart Rate Limiting.
        """
        try:
            logger.debug("Processing job started", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job_id, "title": job.title, "batch_run_id": batch_run_id})

            # --- Handle Wellfound jobs (no scraping/fetching needed) ---
            if job.source and job.source.lower() == "wellfound":
                logger.debug("Processing Wellfound job (fast-path)", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job_id, "source": job.source, "batch_run_id": batch_run_id})
                self.db.update_job_status(job_id, "processed")
                parsed_data = self.fetcher.parse_wellfound_job(job)
                
                # [Optimization] Construct update data directly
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
                    # RSS/Wellfound jobs skip the ingest pipeline, so stamp the cross-source
                    # dedup key now (company is only known post-parse) for the bot's per-user dedup.
                    # Location-aware to match the structured path (framework §9.4).
                    "dedup_key": dedup_key(parsed_data["clean_title"], parsed_data["extracted_company"],
                                           normalize_location(parsed_data.get("extracted_location"))),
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
            source_key = (job.source or "others").lower()

            # --- RATE LIMITING LOGIC ---
            if source_key != "wellfound":
                # If it's NOT Wellfound, we must respect Jina/Scraper limits
                await GLOBAL_JINA_LIMITER.wait_for_slot()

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

            # --- Check for closed application indicators ---
            is_closed, matched_phrase = self.filter.is_application_closed(text_content, source_key)
            if is_closed:
                logger.debug("Job application closed, skipping", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job_id, "matched_phrase": matched_phrase, "status": "closed", "batch_run_id": batch_run_id})
                self.db.update_job_status(job_id, "closed")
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
                # RSS jobs skip the ingest pipeline; stamp the cross-source dedup key now
                # (company is only resolved by extraction) for the bot's per-user dedup.
                # Location-aware to match the structured path (framework §9.4).
                "dedup_key": dedup_key(job.title, company, normalize_location(location)),
            }

            # Embed HERE, in the same write that flips the row to `processed`.
            #
            # The RSS path does not go through `pipeline.ingest` (the discoverer calls
            # `add_jobs` directly), so it does not get the pipeline's inline embedding -- and
            # since the retry sweep was removed on 2026-08-10, nothing else would ever give
            # these rows a vector. This is the equivalent hook for this path.
            #
            # It has to be at the FLIP, not at discovery: a discovered RSS row has no company,
            # no location and no summary yet, so a vector built then would describe a mostly
            # empty document and would be stale the moment extraction filled the fields in.
            #
            # Same contract as the structured path: never blocks the write, never raises.
            update_data.update(self._inline_embedding({
                "title": job.title, "company": company, "category": job.category,
                "location": location, "job_summary": job_summary}))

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

            logger.debug("Job processed", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job_id, "vector_success": bool(vector_success), "status": "processed", "batch_run_id": batch_run_id})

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

            logger.debug("Alert payload prepared", extra={"service": "JobWorkerService", "event_category": "notification", "job_id": job_id, "alert_id": alert_payload.get("id"), "batch_run_id": batch_run_id})
            await self.send_job_alert_to_bot(alert_payload, job_id=job_id)

        except Exception as e:
            logger.exception("Unhandled error processing job", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": getattr(job, "id", None) or job_id, "error_type": type(e).__name__, "error_details": str(e), "batch_run_id": batch_run_id})
            self.db.update_job_status(job_id, "failed")

    async def run_continuous_cycle(self) -> int:
        """
        Processes a batch of jobs sequentially using 'Prefetch & Pace'.
        Returns the number of jobs processed.
        """
        # Generate cycle ID for logging traceability
        cycle_id = str(uuid.uuid4())[:8]
        
        logger.debug("Job processor cycle started", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "pipeline_stage": "cycle_start", "batch_run_id": cycle_id})
        
        jobs_processed = 0
        try:
            # --- 1. Retry failed jobs (Priority) ---
            failed_jobs = self.db.get_recent_failed_jobs(max_count=WORKER_BATCH_SIZE, within_hours=[1, 2])
            
            for i, job in enumerate(failed_jobs):
                logger.debug("Retrying failed job", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "current_slot": i + 1, "batch_size": WORKER_BATCH_SIZE, "job_id": job.id, "batch_run_id": cycle_id})
                
                await self.process_one_job(job, job_id=str(job.id), batch_run_id=cycle_id)
                jobs_processed += 1

                # Check if job is still failed after processing
                refreshed = self.db.jobs.find_one({"_id": job.id})
                if refreshed and refreshed.get("status") == "failed":
                    logger.warning("Job failed again on retry, skipping remaining failed jobs", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "job_id": job.id, "batch_run_id": cycle_id})
                    break

            # --- 2. Fill remaining capacity with Pending Jobs ---
            slots_left = WORKER_BATCH_SIZE - jobs_processed
            
            if slots_left > 0:
                # Optimized: Fetch a batch of Candidate IDs first (Lightweight)
                candidate_ids = self.db.get_pending_job_ids_batch(limit=slots_left)
                
                if not candidate_ids:
                    logger.debug("No more pending jobs found via strategy", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "status": "empty_queue", "batch_run_id": cycle_id})
                
                for i, job_id in enumerate(candidate_ids):
                    # Atomic Step: Try to lock this specific ID
                    job = self.db.lock_specific_job(job_id)
                    
                    if not job:
                        # Race condition: Someone else grabbed it between fetch and lock
                        continue 

                    logger.debug("Processing pending job", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "current_slot": jobs_processed + 1, "batch_size": WORKER_BATCH_SIZE, "batch_run_id": cycle_id})
                    
                    await self.process_one_job(job, job_id=str(job.id), batch_run_id=cycle_id)
                    jobs_processed += 1
                    
                    # Tiny yield to ensure we don't block the event loop if CPU bound
                    await asyncio.sleep(0.01)

            logger.info("Enrichment cycle complete", extra={"event": "enrichment_cycle_complete", "service": "EnrichmentWorker", "outcome": "ok", "attempted": jobs_processed, "batch_run_id": cycle_id})
            
            return jobs_processed

        except Exception as e:
            logger.exception("Unhandled critical error in worker cycle", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "error_type": type(e).__name__, "error_details": str(e), "batch_run_id": cycle_id})
            return jobs_processed
        finally:
            logger.debug("Job processor cycle finished", extra={"service": "JobWorkerService", "event_category": "job_lifecycle", "pipeline_stage": "cycle_end", "jobs_processed": jobs_processed, "batch_run_id": cycle_id})

# NOTE: this module has no standalone entrypoint. The enrichment loop is driven by
# feed/main.py -> run_continuous_enrichment_loop() -> EnrichmentWorker.run_continuous_cycle().
# (A former main() here called a nonexistent run_batch_once() and would crash on launch.)
