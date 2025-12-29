import asyncio
from typing import Any, Dict
import aiohttp
import time
import re

from src.database.db import Database
from src.database.vector_store import VectorStore, VectorStoreError
from src.database.schemas import JobSchema
from src.config import Config
from src.logging_config import get_category_logger

# Use a category logger for job_worker logs
logger = get_category_logger("job_worker")

from src.fetchers.jina import Fetcher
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
JINA_MIN_INTERVAL = 4.0 # seconds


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
                logger.warning("VectorStore health check failed on startup")
        except Exception as e:
            logger.error(f"Failed to initialize VectorStore: {e}", exc_info=True)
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
        logger.info("HTTP session closed.")
        if self.vector_store:
            self.vector_store.close()

    async def send_job_alert_to_bot(self, alert_payload: Dict[str, Any]) -> None:
        """
        Sends structured job alert to Telegram Bot Service API.
        """
        if not self.bot_service_url:
            logger.warning("BOT_SERVICE_URL not set. Skipping Telegram alert.")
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
                    logger.info(
                        f"✅ Job alert sent to Bot Service: {alert_payload.get('id')}"
                    )
                else:
                    text = await response.text()
                    logger.error(
                        f"❌ Bot Service API failed ({response.status}): {text}"
                    )
        except Exception as e:
            # This should NOT stop the worker loop
            logger.error(f"Error sending job alert to Bot Service: {e}", exc_info=True)

    def _ensure_string_salary_range(self, salary):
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

    async def _store_job_embedding(
        self, job_id: str, text: str, metadata: dict
    ) -> bool:
        """
        Store job embedding to vector database asynchronously.
        """
        if not self.vector_store:
            logger.error("VectorStore not initialized. Cannot store embedding.")
            return False

        try:
            logger.debug(f"Storing embedding for job {job_id}...")
            success = await asyncio.to_thread(
                self.vector_store.store_processed_data,
                post_id=job_id,
                text=text,
                metadata=metadata,
            )

            if success:
                logger.info(f"✅ Vector embedding stored for job {job_id}")
            else:
                logger.warning(f"⚠️ Vector storage returned False for job {job_id}")

            return success

        except VectorStoreError as e:
            logger.error(
                f"Vector storage failed for job {job_id}: {e}",
                exc_info=False,
            )
            return False
        except Exception as e:
            logger.error(
                f"Unexpected error storing vector for job {job_id}: {e}", exc_info=True
            )
            return False

    async def process_one_job(self, job: JobSchema) -> None:
        """
        Runs the full Jina → AI → DB → Vector → Bot pipeline for one job.
        """
        try:
            logger.info(f"📋 Processing job: {job.id} ({job.title})")

            # --- 1. SPECIAL HANDLING FOR INDEED/WELLFOUND ---
            if job.source in ["Wellfound", "Indeed"]:
                logger.info(f"Processing {job.source} job: {job.id}. Skipping Jina/AI extraction.")
                self.db.update_job_status(job.id, "processed")

                # A. Setup variables
                raw_title = job.title
                clean_title = raw_title
                extracted_location = ""

                # B. Clean the source suffix first
                if job.source:
                    clean_title = re.sub(f" - {job.source}.*", "", clean_title, flags=re.IGNORECASE)
                    clean_title = re.sub(r" - .*\.com$", "", clean_title, flags=re.IGNORECASE)

                # C. LOCATION MATCHING LOGIC (List Approach)
                # Sort locations by length (descending)
                sorted_locations = sorted(INDIAN_LOCATIONS, key=len, reverse=True)
                found_location = False

                for loc in sorted_locations:
                    # Regex: hyphen/comma, optional space, city, end of string
                    pattern = fr"[-,]\s*{re.escape(loc)}.*$" 
                    match = re.search(pattern, clean_title, re.IGNORECASE)
                    
                    if match:
                        extracted_location = match.group(0).strip(" -,")
                        clean_title = clean_title[:match.start()].strip(" -,")
                        found_location = True
                        break 
                
                # D. Fallback: If no list match, but " - " exists (Handling unknown small towns)
                if not found_location and " - " in clean_title:
                    parts = clean_title.rsplit(" - ", 1)
                    # Safety check: locations are usually short (< 30 chars)
                    if len(parts) == 2 and len(parts[1]) < 30: 
                        extracted_location = parts[1]
                        clean_title = parts[0]

                # E. Build Payload with CLEANED data
                alert_payload = {
                    "id": job.id,
                    "title": job.title,            
                    "job_url": job.job_url,
                    "company": job.company or "",
                    "category": job.category,
                    "location": extracted_location,  
                    "job_type": "",
                    "experience_required": "",
                    "salary_range": "",
                    "job_summary": "",
                    "tech_stack_must_have": [],
                    "tech_stack_good_to_have": [],
                }
                
                await self.send_job_alert_to_bot(alert_payload)
                return 

            # --- 2. STANDARD JINA FLOW (For other sources) ---
            markdown_content = await self.fetcher.get_jina_content(job.job_url)
            if not markdown_content:
                logger.warning(
                    f"Failed to get Jina content for {job.id}. Marking as 'failed'."
                )
                self.db.update_job_status(job.id, "failed")
                return

            platform = (job.source or "default").lower()
            filtered_text = self.filter.filter_markdown(
                markdown_content, platform=platform
            )
            extracted_data = await self.extractor.extract_details_with_ai(filtered_text)

            if not extracted_data:
                logger.warning(f"Failed to extract AI data for {job.id}. Marking as 'failed'.")
                self.db.update_job_status(job.id, "failed")
                return

            company = extracted_data.get("company_name") or job.company
            location = extracted_data.get("location")
            job_type = extracted_data.get("job_type")
            exp = extracted_data.get("experience_required")
            salary = self._ensure_string_salary_range(extracted_data.get("salary_range"))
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

            self.db.update_job_details(job.id, update_data)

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
                job_id=job.id, text=markdown_content, metadata=vector_payload
            )

            if not vector_success:
                logger.warning(
                    f"Vector storage failed for {job.id}, but continuing with alert send."
                )

            status_icon = "✅" if vector_success else "⚠️"
            vector_status = "✓" if vector_success else "✗"
            logger.info(
                f"{status_icon} Successfully processed job: {job.id} "
                f"(MongoDB: ✓, Vector: {vector_status})"
            )

            alert_payload = {
                "id": job.id,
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

            logger.info(f"Alert payload prepared: {alert_payload}")
            await self.send_job_alert_to_bot(alert_payload)

        except Exception as e:
            logger.error(f"Unhandled error processing job {job.id}: {e}", exc_info=True)
            self.db.update_job_status(job.id, "failed")

    async def run_batch_once(self) -> None:
        """
        Main worker logic using "Locker-Processor Loop".
        """
        logger.info("--- 👷 Starting Job Processor Batch ---")
        jobs_processed = 0
        try:
            for i in range(WORKER_BATCH_SIZE):
                start_time = time.time()
                logger.info(f"Batch capacity: {i + 1}/{WORKER_BATCH_SIZE}")
                job = self.db.get_and_lock_pending_job()
                if not job:
                    logger.info("No more pending jobs. Batch complete.")
                    break

                await self.process_one_job(job)
                jobs_processed += 1

                # 3. Dynamic Pacing logic
                end_time = time.time()
                elapsed_time = end_time - start_time
                
                # We only sleep if the job processed FASTER than our safety limit
                if elapsed_time < JINA_MIN_INTERVAL:
                    sleep_needed = JINA_MIN_INTERVAL - elapsed_time
                    logger.info(f"Processed fast ({elapsed_time:.2f}s). Sleeping {sleep_needed:.2f}s for safety.")
                    await asyncio.sleep(sleep_needed)
                else:
                    logger.info(f"Processed in {elapsed_time:.2f}s. No sleep needed.")

            logger.info(
                f"--- 👷 Job Processor Batch Complete. Processed {jobs_processed} jobs. ---"
            )

        except Exception as e:
            logger.error(
                f"Unhandled critical error in worker batch: {e}", exc_info=True
            )
        finally:
            logger.info("--- Job Processor run finished. ---")


async def main():
    """Main function to run the service in a continuous loop."""
    sleep_duration = 60 * 5  # 5 minutes
    while True:
        try:
            async with JobWorkerService() as service:
                await service.run_batch_once()
        except Exception as e:
            logger.error(f"Unexpected error in main loop: {e}", exc_info=True)

        logger.info(f"Sleeping for {sleep_duration} seconds.")
        await asyncio.sleep(sleep_duration)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("AI job_worker service stopped by user.")
