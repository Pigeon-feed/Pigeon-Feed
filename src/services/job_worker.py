import asyncio
import aiohttp
import json
import datetime
import tiktoken
from typing import Any, Dict, Optional
import google.generativeai as genai
from google.api_core import exceptions as gemini_exceptions
from openai import AsyncOpenAI, RateLimitError, APIError
from google.generativeai.types import GenerationConfig
from src.database.db import Database
from src.database.vector_store import VectorStore, VectorStoreError
from src.database.schemas import JobSchema
from src.config import logger, Config

# --- CONSTANTS ---
# Jina free tier: 20 RPM → wait 3s per request minimum
JINA_REQUEST_DELAY_SECONDS = 10
# Process up to 20 jobs per run (one batch)
WORKER_BATCH_SIZE = 20

MAX_TOKEN_LIMIT = 3000
# 4 chars per token (approx)
MAX_CHAR_LIMIT = MAX_TOKEN_LIMIT * 4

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


AI_JSON_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "company_name": {
            "type": "STRING",
            "description": "The name of the company hiring. Use 'null' if not found.",
        },
        "location": {
            "type": "STRING",
            "description": "Primary city/state (e.g., 'San Francisco, CA'), 'Remote', 'Hybrid', 'Onsite', or 'Multiple Locations'. Infer from text like 'work from home'.",
        },
        "job_type": {
            "type": "STRING",
            "description": "The main employment type. Infer from text. Use 'null' if not found.",
            "enum": ["Full-time", "Part-time", "Internship", "null"],
        },
        "experience_required": {
            "type": "STRING",
            "description": "Specific experience level, e.g., '2+ years', 'Entry-level', 'Senior (5-8 years)'. Use 'null' if not mentioned.",
        },
        "salary_range": {
            "type": "STRING",
            "description": "Extracted salary, e.g., '$120k - $140k', 'Up to ₹20 LPA', 'Competitive'. Use 'null' if not mentioned.",
        },
        "tech_stack": {
            "type": "OBJECT",
            "description": "The technologies mentioned in the job post.",
            "properties": {
                "must_have": {
                    "type": "ARRAY",
                    "description": "List of required technologies (e.g., Python, React, AWS).",
                    "items": {"type": "STRING"},
                },
                "good_to_have": {
                    "type": "ARRAY",
                    "description": "List of preferred/bonus technologies (e.g., Docker, TypeScript).",
                    "items": {"type": "STRING"},
                },
            },
        },
        "job_summary": {
            "type": "STRING",
            "description": "A very concise 1-2 *sentence* summary of the role's core responsibility. Use 'null' if not possible.",
        },
    },
    "required": [
        "company_name",
        "location",
        "job_type",
        "experience_required",
        "salary_range",
        "tech_stack",
        "job_summary",
    ],
}

ALLOW_LIST_KEYWORDS = {
    "responsibilities",
    "what you'll do",
    "about the role",
    "about the team",
    "job description",
    "project role",
    "the role",
    "job summary",
    "is responsible for",
    "we are looking for",
    "required qualifications",
    "experience",
    "requirements",
    "qualifications",
    "what you have",
    "your background",
    "seniority level",
    "minimum",
    "year(s) of experience",
    "preferred qualifications",
    "must have skills",
    "skills",
    "tech stack",
    "technologies",
    "must-have",
    "good-to-have",
    "optional skills",
    "devops",
    "scripting",
    "cloud",
    "python",
    "java",
    "c++",
    "ansible",
    "aws",
    "azure",
    "docker",
    "kubernetes",
    "react",
    "location",
    "remote",
    "hybrid",
    "onsite",
    "work from office",
    "mode",
    "job type",
    "employment type",
    "full-time",
    "part-time",
    "internship",
    "permanent",
    "contract",
    "salary",
    "compensation",
    "pay",
    "rate",
    "lpa",
    "usd",
    "disclosed",
    "$",
}

BLOCK_LIST_KEYWORDS = {
    "apply for this job",
    "first name*",
    "last name*",
    "resume/cv",
    "voluntary self-identification",
    "disability status",
    "veteran status",
    "skip to main content",
    "similar jobs",
    "people also viewed",
    "similar searches",
    "explore collaborative articles",
    "linkedin ©",
    "privacy policy",
    "terms & conditions",
    "user agreement",
    "cookie policy",
    "jobs you might be interested in",
    "connect with us",
    "all rights reserved",
    "sign in",
    "join now",
    "forgot password",
    "welcome back",
    "beware of imposters",
    "salary insights",
    "benefits & perks",
    "report issue",
    "fraud alert",
    "info edge (india) ltd",
    "people also viewed",
    "similar searches",
}


def configure_gemini_model():
    """Configures and returns the Gemini GenerativeModel."""
    try:
        api_key = Config.get_current_api_key()
        if not api_key:
            logger.error("No Gemini API Key available for configuration.")
            return None
        genai.configure(api_key=api_key)

        generation_config = GenerationConfig(
            temperature=0.2,
            top_p=1,
            top_k=1,
            max_output_tokens=2048,
            response_mime_type="application/json",
            response_schema=AI_JSON_SCHEMA,
        )

        model = genai.GenerativeModel(
            model_name="gemini-2.0-flash-lite", generation_config=generation_config
        )
        logger.info("Gemini AI model configured successfully.")
        return model
    except Exception as e:
        logger.error(f"Failed to configure AI model: {e}", exc_info=True)
        return None


def configure_groq_client():
    """Configures and returns the Groq OpenAI-compatible client."""
    try:
        if not Config.GROQ_API_KEY:
            logger.warning("GROQ_API_KEY not found. Groq client will not be available.")
            return None

        client = AsyncOpenAI(
            api_key=Config.GROQ_API_KEY,
            base_url="https://api.groq.com/openai/v1",
        )
        logger.info("✅ Groq AI client configured successfully.")
        return client
    except Exception as e:
        logger.error(f"Failed to configure Groq client: {e}", exc_info=True)
        return None


gemini_model = configure_gemini_model()
groq_client = configure_groq_client()

AI_PROMPT_TEMPLATE = """
You are a precise job-posting parser. Extract EXACTLY the JSON below. 
NEVER add explanations, never change field names, never use markdown.

**CRITICAL RULES**:
1. Return **only valid JSON** (no trailing commas, no comments).
2. Use **null** for missing strings, **[]** for empty arrays.
3. Follow the **exact schema** – no extra fields.
4. Be **conservative**: if unsure, use null.

---

**STRICT FIELD RULES**:

**company_name**: Exact company name. If not found → null

**location**:
- "Remote" → if ANY of: remote, wfh, work from home, fully remote, anywhere
- "Hybrid" → if: hybrid, mix, partial remote
- "Multiple Locations" → if 2+ cities mentioned
- "Onsite" → if: onsite, in-office, no city
- Otherwise: **primary city only**, format: "City, State" or "City, Country"
  - Examples: "Bangalore, India", "San Francisco, CA", "London, UK"
  - **Use common English spellings**: Bengaluru → Bangalore

**job_type**:
- Must be one of: "Full-time", "Part-time", "Contract", "Internship"
- Infer from: "12-month", "contract", "intern", "summer", "temporary"
- Default: "Full-time" only if strongly implied (e.g., "permanent role")
- Otherwise: null

**experience_required**:
- Extract **exact phrase** if present (e.g., "3+ years", "5-7 years")
- If level only: 
  - "Fresher", "Entry-level", "Graduate" → "0-1 years"
  - "Junior" → "1-3 years"
  - "Mid-level", "Intermediate" → "3-6 years"
  - "Senior", "Lead", "Staff" → "5+ years"
  - "Principal", "Architect" → "8+ years"
- If no number or level → null

**salary_range**:
- Extract exact: "$120k - $140k", "₹15-20 LPA", "€80,000 - €100,000"
- Include currency and unit (LPA, CTC, etc.)
- If "competitive", "market rate" → null
- If not found → null

**tech_stack**:
- `must_have`: skills under "Requirements", "Must have", "Required"
- `good_to_have`: under "Preferred", "Nice to have", "Bonus"
- If no section → all in `must_have`
- Clean: lowercase, no duplicates, no bullets

**job_summary**:
- 1-2 short sentences
- Focus: **core goal of the role**
- Example: "Build and scale backend services using Python and AWS."
- If unclear → null

---

**OUTPUT JSON SCHEMA** (EXACT):
{{
  "company_name": "string or null",
  "location": "string or null",
  "job_type": "Full-time|Part-time|Contract|Internship|null",
  "experience_required": "string or null",
  "salary_range": "string or null",
  "tech_stack": {{
    "must_have": ["string"],
    "good_to_have": ["string"]
  }},
  "job_summary": "string or null"
}}

---

Job Posting Text:
---
{{job_markdown}}
---
"""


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

    async def get_jina_content(self, url: str) -> Optional[str]:
        """
        Fetches clean, reader-friendly markdown from Jina AI.

        Args:
            url: Job posting URL

        Returns:
            Markdown content or None if failed
        """
        jina_reader_url = f"https://r.jina.ai/{url}"

        logger.info(f"Fetching content from Jina for: {url}")
        try:
            async with self.session.get(jina_reader_url, timeout=60) as response:
                if response.status == 200:
                    content = await response.text()
                    return content
                else:
                    logger.error(
                        f"Jina request failed with status {response.status} for {url}"
                    )
                    return None
        except asyncio.TimeoutError:
            logger.error(f"Jina request timed out for {url}")
            return None
        except Exception as e:
            logger.error(f"Error fetching from Jina: {e}", exc_info=True)
            return None

    @staticmethod
    def filter_markdown_for_groq(original_markdown):
        """
        Filters markdown using a two-pass system to remove noise
        and then select relevant data for the Groq API.
        """
        original_length = len(original_markdown)
        # Split by paragraphs or large blocks
        clean_blocks = []
        for block in original_markdown.split("\n\n"):
            block_lower = block.lower()
            is_noise = any(
                noise_word in block_lower for noise_word in BLOCK_LIST_KEYWORDS
            )
            if not is_noise:
                clean_blocks.append(block)
        clean_markdown = "\n\n".join(clean_blocks)
        clean_length = len(clean_markdown)

        # Always keep the first 1000 characters.
        header_length = min(len(clean_markdown), 1000)
        header = clean_markdown[:header_length]
        body = clean_markdown[header_length:]
        final_blocks = [header]
        for line in body.split("\n"):
            if not line.strip():
                continue
            line_lower = line.lower()
            is_relevant = any(
                allow_word in line_lower for allow_word in ALLOW_LIST_KEYWORDS
            )
            if is_relevant:
                final_blocks.append(line)
        filtered_markdown = "\n".join(final_blocks)
        filtered_length = len(filtered_markdown)

        # Truncate if needed
        truncated = False
        if len(filtered_markdown) > MAX_CHAR_LIMIT:
            logger.info(
                f"Warning: Original filtered size ({len(filtered_markdown)} chars) exceeded limit. Truncating to {MAX_CHAR_LIMIT} chars."
            )
            filtered_markdown = filtered_markdown[:MAX_CHAR_LIMIT]
            truncated = True

        # --- LOGGING ---
        removed_chars = original_length - filtered_length
        logger.info(
            f"Markdown filtering: original={original_length} chars, "
            f"after block filter={clean_length} chars, "
            f"final filtered={filtered_length} chars, "
            f"removed={removed_chars} chars, "
            f"{'truncated to MAX_CHAR_LIMIT' if truncated else 'not truncated'}."
        )
        try:
            enc = tiktoken.get_encoding("cl100k_base")
            original_tokens = len(enc.encode(original_markdown))
            filtered_tokens = len(enc.encode(filtered_markdown))
            logger.info(
                f"Token count: original={original_tokens}, filtered={filtered_tokens}, "
                f"removed={original_tokens - filtered_tokens} tokens."
            )
        except Exception as e:
            logger.warning(f"Could not compute token count: {e}")

        return filtered_markdown

    async def extract_details_with_ai(self, markdown_content: str) -> Optional[dict]:
        """
        Extracts job details using AI (Groq primary, Gemini fallback).

        Args:
            markdown_content: Job posting markdown from Jina

        Returns:
            Extracted job details dict or None if failed
        """
        global gemini_model
        prompt = AI_PROMPT_TEMPLATE.format(job_markdown=markdown_content)

        # --- STAGE 1: TRY PRIMARY (GROQ) ---
        if groq_client:
            try:
                logger.info(f"Groq request at {datetime.datetime.now().isoformat()}")
                logger.info("Sending content to AI (Primary: Groq)...")
                chat_completion = await groq_client.chat.completions.create(
                    messages=[
                        {
                            "role": "system",
                            "content": "You are a helpful assistant designed to output JSON.",
                        },
                        {
                            "role": "user",
                            "content": prompt,
                        },
                    ],
                    model="llama-3.1-8b-instant",
                    temperature=0.2,
                    response_format={"type": "json_object"},
                )
                response_text = chat_completion.choices[0].message.content
                json_response = json.loads(response_text)
                logger.info("✅ AI extraction successful (Groq).")
                return json_response

            except (RateLimitError, APIError) as e:
                logger.critical(
                    f"Groq API Error: {e}. Triggering alert and falling back to Gemini."
                )
                api_client = BotApiClient()
                api_client.send_groq_api_key_failed_alert()
                # Proceed to fallback
            except Exception as e:
                logger.error(f"Unexpected error with Groq: {e}", exc_info=True)
                logger.warning("Falling back to Gemini due to unexpected Groq error.")

        # --- STAGE 2: FALLBACK TO GEMINI ---
        logger.warning("Attempting extraction with fallback (Gemini)...")
        if not Config.GEMINI_API_KEYS:
            logger.error("No Gemini API keys configured for fallback. Aborting.")
            return None

        max_retries = len(Config.GEMINI_API_KEYS)
        backoff_delay = 20

        for attempt in range(max_retries):
            try:
                if not gemini_model:
                    logger.error("Gemini fallback model not available.")
                    break

                logger.info(
                    f"Sending content to Gemini (Attempt {attempt + 1}/{max_retries})..."
                )
                response = await gemini_model.generate_content_async(prompt)

                json_response = json.loads(response.text)
                logger.info("✅ AI extraction successful (Gemini Fallback).")
                return json_response

            except gemini_exceptions.ResourceExhausted as e:
                logger.warning(f"Gemini API key rate limit hit (429).")
                if attempt >= max_retries - 1:
                    logger.critical("ALL GEMINI FALLBACK KEYS FAILED.")
                    break

                logger.info(f"Backing off for {backoff_delay}s...")
                await asyncio.sleep(backoff_delay)
                backoff_delay *= 2

                Config.switch_to_next_api_key()
                gemini_model = configure_gemini_model()

            except Exception as e:
                logger.error(
                    f"Unexpected error during Gemini fallback: {e}", exc_info=True
                )
                break

        # All attempts failed
        logger.error("All fallback attempts with Gemini failed.")
        api_client = BotApiClient()
        api_client.send_all_api_keys_exhausted_alert()
        return None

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

        Since embedding generation is CPU-bound, we run it in a thread pool
        to avoid blocking the async event loop.

        Args:
            job_id: Unique job identifier
            text: Full text to embed (from Jina)
            metadata: Job metadata for filtering

        Returns:
            True if successful, False otherwise
        """
        if not self.vector_store:
            logger.error("VectorStore not initialized. Cannot store embedding.")
            return False

        try:
            logger.debug(f"Storing embedding for job {job_id}...")

            # Run blocking vector store operation in thread pool
            # This prevents blocking the async event loop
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
            # Vector store operation failed (network, rate-limit, validation)
            logger.error(
                f"Vector storage failed for job {job_id}: {e}",
                exc_info=False,  # Already logged in VectorStore
            )
            return False
        except Exception as e:
            # Unexpected error
            logger.error(
                f"Unexpected error storing vector for job {job_id}: {e}", exc_info=True
            )
            return False

    async def process_one_job(self, job: JobSchema) -> None:
        """
        Runs the full Jina → AI → DB → Vector → Bot pipeline for one job.

        Args:
            job: Job schema object from database
        """
        try:
            logger.info(f"📋 Processing job: {job.id} ({job.title})")

            # Skip Jina for certain sources (known to fail with Jina)
            if job.source in ["Wellfound", "Indeed"]:
                logger.info(
                    f"Job source is {job.source}, skipping Jina. "
                    "Sending alert without metadata extraction."
                )
                self.db.update_job_status(job.id, "processed")

                # Send minimal alert
                alert_payload = {
                    "id": job.id,
                    "title": job.title,
                    "job_url": job.job_url,
                    "company": job.company or "",
                    "category": job.category,
                    "location": "",
                    "job_type": "",
                    "experience_required": "",
                    "salary_range": "",
                    "job_summary": "",
                    "tech_stack_must_have": [],
                    "tech_stack_good_to_have": [],
                }
                await self.send_job_alert_to_bot(alert_payload)
                return

            # Step 1: Fetch content with Jina
            markdown_content = await self.get_jina_content(job.job_url)
            if not markdown_content:
                logger.warning(
                    f"Failed to get Jina content for {job.id}. Marking as 'failed'."
                )
                self.db.update_job_status(job.id, "failed")
                return

            # Truncate for AI processing
            filtered_text = self.filter_markdown_for_groq(markdown_content)

            # Step 2: Extract data with AI
            extracted_data = await self.extract_details_with_ai(filtered_text)
            if not extracted_data:
                logger.warning(
                    f"Failed to extract AI data for {job.id}. Marking as 'failed'."
                )
                self.db.update_job_status(job.id, "failed")
                return

            # Step 3: Prepare update data
            tech_stack = extracted_data.get("tech_stack") or {}
            must_have_list = tech_stack.get("must_have") or []
            good_to_have_list = tech_stack.get("good_to_have") or []

            update_data = {
                "company": extracted_data.get("company_name") or job.company,
                "location": extracted_data.get("location"),
                "job_type": extracted_data.get("job_type"),
                "status": "processed",
                "job_summary": extracted_data.get("job_summary"),
                "experience_required": extracted_data.get("experience_required"),
                "salary_range": self._ensure_string_salary_range(
                    extracted_data.get("salary_range")
                ),
                "tech_stack_must_have": must_have_list,
                "tech_stack_good_to_have": good_to_have_list,
            }

            # Step 4: Update MongoDB (source of truth)
            self.db.update_job_details(job.id, update_data)

            # Step 5: Store vector embedding (non-blocking failure)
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

            # Store embedding asynchronously (thread pool)
            vector_success = await self._store_job_embedding(
                job_id=job.id,
                text=markdown_content,  # Full Jina markdown for embedding
                metadata=vector_payload,
            )

            if not vector_success:
                logger.warning(
                    f"Vector storage failed for {job.id}, "
                    "but continuing with alert send (MongoDB is source of truth)"
                )

            status_icon = "✅" if vector_success else "⚠️"
            vector_status = "✓" if vector_success else "✗"
            logger.info(
                f"{status_icon} Successfully processed job: {job.id} "
                f"(MongoDB: ✓, Vector: {vector_status})"
            )

            # Step 6: Send alert to Telegram bot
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

            await self.send_job_alert_to_bot(alert_payload)

        except Exception as e:
            logger.error(f"Unhandled error processing job {job.id}: {e}", exc_info=True)
            self.db.update_job_status(job.id, "failed")

    async def run_batch_once(self) -> None:
        """
        Main worker logic using "Locker-Processor Loop".

        Processes up to WORKER_BATCH_SIZE jobs in one run, respecting Jina rate limits.
        Called by scheduler every 10 minutes.
        """
        logger.info("--- 👷 Starting Job Processor Batch ---")
        jobs_processed = 0

        try:
            for i in range(WORKER_BATCH_SIZE):
                logger.info(f"Batch capacity: {i + 1}/{WORKER_BATCH_SIZE}")

                # Atomically get and lock the next pending job
                job = self.db.get_and_lock_pending_job()

                if not job:
                    logger.info("No more pending jobs. Batch complete.")
                    break

                # Process this job
                await self.process_one_job(job)
                jobs_processed += 1

                # Wait for Jina rate limit (20 RPM)
                logger.info(
                    f"Waiting {JINA_REQUEST_DELAY_SECONDS}s for Jina rate limit..."
                )
                await asyncio.sleep(JINA_REQUEST_DELAY_SECONDS)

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
