import asyncio
import aiohttp
import json
import tiktoken
from typing import Any, Dict, Optional
import google.generativeai as genai
from google.api_core import exceptions as gemini_exceptions
from openai import AsyncOpenAI, RateLimitError, APIError
from google.generativeai.types import GenerationConfig
from src.database.db import Database
from src.database.vector_store import VectorStore
from src.database.schemas import JobSchema
from src.config import logger, Config

# --- CONSTANTS ---
# Jina free tier limit: 20 RPM. 60s / 20 = 3s per request.
JINA_REQUEST_DELAY_SECONDS = 10
# Process up to 20 jobs per run (one minute's worth of Jina quota)
WORKER_BATCH_SIZE = 20

# --- IMPORT BOT API CLIENT FOR ALERTS ---
try:
    from src.notifier.bot_api_client import BotApiClient
except ImportError:
    # Create a dummy class if the import fails, so the app doesn't crash.
    logger.warning("Could not import BotApiClient. Critical alerts will be disabled.")
    class BotApiClient:
        def send_all_api_keys_exhausted_alert(self):
            return False

# --- AI CONFIGURATION ---

# Define the exact JSON schema we want the AI to return
AI_JSON_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "company_name": {
            "type": "STRING",
            "description": "The name of the company hiring. Use 'null' if not found."
        },
        "location": {
            "type": "STRING",
            "description": "Primary city/state (e.g., 'San Francisco, CA'), 'Remote', 'Hybrid', 'Onsite', or 'Multiple Locations'. Infer from text like 'work from home'."
        },
        "job_type": {
            "type": "STRING",
            "description": "The main employment type. Infer from text. Use 'null' if not found.",
            "enum": ["Full-time", "Part-time", "Contract", "Internship", "Temporary", "null"]
        },
        "experience_required": {
            "type": "STRING",
            "description": "Specific experience level, e.g., '2+ years', 'Entry-level', 'Senior (5-8 years)'. Use 'null' if not mentioned."
        },
        "salary_range": {
            "type": "STRING",
            "description": "Extracted salary, e.g., '$120k - $140k', 'Up to ₹20 LPA', 'Competitive'. Use 'null' if not mentioned."
        },
        "tech_stack": {
            "type": "OBJECT",
            "description": "The technologies mentioned in the job post.",
            "properties": {
                "must_have": {
                    "type": "ARRAY",
                    "description": "List of required technologies (e.g., Python, React, AWS).",
                    "items": {"type": "STRING"}
                },
                "good_to_have": {
                    "type": "ARRAY",
                    "description": "List of preferred/bonus technologies (e.g., Docker, TypeScript).",
                    "items": {"type": "STRING"}
                }
            }
        },
        "job_summary": {
            "type": "STRING",
            "description": "A very concise 1-2 *sentence* summary of the role's core responsibility. Use 'null' if not possible."
        }
    },
    "required": ["company_name", "location", "job_type", "experience_required", "salary_range", "tech_stack", "job_summary"]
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
            response_schema=AI_JSON_SCHEMA
        )

        model = genai.GenerativeModel(
            model_name="gemini-2.0-flash-lite", # Using the latest 2.0 Flash Lite
            generation_config=generation_config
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
Analyze the following job posting text.
You must extract the information as a JSON object matching the provided schema.
Be meticulous. If a value is not found, you MUST use "null" for string fields or an empty array `[]` for array fields (like in tech_stack).

**Instructions for specific fields:**
1.  **location**:
    * If it mentions "work from home", "WFH", or "remote", use "Remote".
    * If it mentions "hybrid" or a mix of in-office and remote, use "Hybrid".
    * If it mentions multiple cities/states (e.g., "SF, NY, or Austin"), use "Multiple Locations".
    * If it just says "Onsite" without a city, use "Onsite".
    * Otherwise, extract the primary city/state (e.g., "Bangalore, India").
2.  **job_type**:
    * Infer this. "12-month assignment" means "Contract". "Summer role" means "Internship".
    * If not mentioned, it's often "Full-time", but use "null" if truly uncertain.
3.  **experience_required**:
    * Find specific numbers like "2+ years", "5 years", or levels like "Senior", "Junior", "Fresher", "Entry-level".
4.  **salary_range**:
    * Find any mention of compensation (e.g., "$100k", "₹15-20 LPA", "€80,000").
5.  **tech_stack**: 
    * Populate `must_have` with skills listed under "Requirements", "Must-Haves", "Core Skills".
    * Populate `good_to_have` with skills listed under "Preferred", "Bonus", "Nice to Have".
    * If no distinction is made, put all skills in `must_have`.
6.  **job_summary**:
    * Write a 1-2 *sentence* summary of the role's main goal, not a list of duties.

Job Posting Text:
---
{job_markdown}
---
"""


class JobWorkerService:
    def __init__(self):
        self.db = Database()
        self.vector_store = VectorStore()
        self.bot_service_url = Config.BOT_SERVICE_URL
        self.bot_api_key = Config.WORKER_API_KEY
        self.bot_api_headers = {
            "User-Agent": "PigeonBot-AI-Worker/1.0",
            "Authorization": f"Bearer {self.bot_api_key}"
        }
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": "PigeonBot-AI-Worker/1.0"}
        )
        logger.info("✅ JobWorkerService initialized.")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.session.close()
        logger.info("Http session closed.")
        
        
    async def send_job_alert_to_bot(self, alert_payload: Dict[str, Any]):
        """
        Sends the structured job alert to the Telegram Bot Service API.
        Uses the existing aiohttp session.
        """
        if not self.bot_service_url:
            logger.warning("BOT_SERVICE_URL not set. Skipping Telegram alert.")
            return

        alert_endpoint = f"{self.bot_service_url}/api/v1/job-alert"
        
        try:
            # We must use self.bot_api_headers here for auth
            async with self.session.post(
                alert_endpoint, 
                json=alert_payload, 
                headers=self.bot_api_headers, 
                timeout=15
            ) as response:
                if response.status == 200:
                    logger.info(f"Successfully sent job alert to Bot Service for job: {alert_payload.get('id')}")
                else:
                    text = await response.text()
                    logger.error(f"Bot Service API failed for job alert {alert_payload.get('id')}: {response.status} - {text}")
        except Exception as e:
            # This should NOT stop the worker loop.
            logger.error(f"Error sending job alert to Bot Service: {e}", exc_info=True)



    async def get_jina_content(self, url: str) -> Optional[str]:
        """Fetches clean, reader-friendly markdown from Jina AI."""
        jina_reader_url = f"https://r.jina.ai/{url}"
            
        logger.info(f"Fetching content from Jina for: {url}")
        try:
            async with self.session.get(jina_reader_url, timeout=60) as response:
                if response.status == 200:
                    content = await response.text()
                    return content
                else:
                    logger.error(f"Jina request failed with status {response.status} for {url}")
                    return None
        except asyncio.TimeoutError:
            logger.error(f"Jina request timed out for {url}")
            return None
        except Exception as e:
            logger.error(f"Error fetching from Jina: {e}", exc_info=True)
            return None

    def truncate_jina_markdown(self, markdown: str) -> str:
        """
        Truncates Jina markdown to be safely under a token limit.
        Keeps the top N tokens (default 5900) to ensure Groq safety.
        """
        if not markdown:
            return markdown

        # --- Step 1: Define a safe token limit ---
        # 5900 is a good, safe number for a 6000-token context
        MAX_TOKENS = 5300

        try:
            # "cl100k_base" is the standard tokenizer for GPT-3.5/4 and many modern models.
            # It's fast and a very good approximation.
            tokenizer = tiktoken.get_encoding("cl100k_base")
        except Exception as e:
            logger.error(f"Failed to load tiktoken encoder: {e}. Defaulting to no truncation.")
            # Fallback: if tiktoken fails, return the original text
            # (or you could revert to your old char-based logic here as a fallback)
            return markdown

        # --- Step 2: Tokenize the entire text ---
        # This is very fast, even for large texts
        all_tokens = tokenizer.encode(markdown)
        total_tokens = len(all_tokens)

        # --- Step 3: Check if truncation is needed ---
        if total_tokens <= MAX_TOKENS:
            logger.info(f"Jina markdown is within token limit ({total_tokens} tokens). No truncation needed.")
            return markdown.strip()

        # --- Step 4: Truncate the token list and decode back to text ---
        truncated_tokens = all_tokens[:MAX_TOKENS]
        
        # Decode the tokens back into a UTF-8 string
        # This is much safer than slicing the string by characters.
        truncated_text = tokenizer.decode(truncated_tokens)

        logger.info(f"Truncated Jina markdown: kept {len(truncated_tokens)} / {total_tokens} tokens.")
        return truncated_text.strip()

    async def extract_details_with_ai(self, markdown_content: str) -> Optional[dict]:
        """
        Extracts details using Groq as primary and Gemini as fallback.
        """
        global gemini_model # Allow modification on fallback
        prompt = AI_PROMPT_TEMPLATE.format(job_markdown=markdown_content)

        # --- STAGE 1: TRY PRIMARY (GROQ) ---
        if groq_client:
            try:
                logger.info("Sending content to AI model (Primary: Groq)...")
                chat_completion = await groq_client.chat.completions.create(
                    messages=[
                        {
                            "role": "system",
                            "content": "You are a helpful assistant designed to output JSON."
                        },
                        {
                            "role": "user",
                            "content": prompt,
                        }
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
                logger.critical(f"Groq API Error: {e}. Triggering alert and falling back to Gemini.")
                # Send a specific alert that the primary service failed
                api_client = BotApiClient()
                api_client.send_groq_api_key_failed_alert()
                # Do not return; proceed to the fallback
            except Exception as e:
                logger.error(f"An unexpected error occurred with Groq: {e}", exc_info=True)
                logger.warning("Falling back to Gemini due to unexpected Groq error.")
                # Proceed to fallback
        
        # --- STAGE 2: FALLBACK TO GEMINI (if Groq failed or was not configured) ---
        logger.warning("Attempting extraction with fallback (Gemini)...")
        if not Config.GEMINI_API_KEYS:
            logger.error("No Gemini API keys configured for fallback. Aborting.")
            return None

        max_retries = len(Config.GEMINI_API_KEYS)
        backoff_delay = 20  # Start with a more patient 20-second backoff

        for attempt in range(max_retries):
            try:
                if not gemini_model: # Ensure model is configured
                    logger.error("Gemini fallback model not available.")
                    break

                logger.info(f"Sending content to Gemini (Attempt {attempt + 1}/{max_retries})...")
                response = await gemini_model.generate_content_async(prompt)
                
                json_response = json.loads(response.text)
                logger.info("✅ AI extraction successful (Gemini Fallback).")
                return json_response

            except gemini_exceptions.ResourceExhausted as e:
                logger.warning(f"Gemini API key rate limit hit (429).")
                if attempt >= max_retries - 1:
                    logger.critical("ALL GEMINI FALLBACK KEYS FAILED.")
                    break # Last attempt failed, exit loop to send final alert

                logger.info(f"Backing off for {backoff_delay}s...")
                await asyncio.sleep(backoff_delay)
                backoff_delay *= 2  # Double delay for next time

                Config.switch_to_next_api_key()
                gemini_model = configure_gemini_model() # Reconfigure with new key

            except Exception as e:
                logger.error(f"Unexpected error during Gemini fallback: {e}", exc_info=True)
                break # Stop on other unexpected errors

        # This code is only reached if all fallback attempts fail
        logger.error("All fallback attempts with Gemini failed.")
        api_client = BotApiClient()
        api_client.send_all_api_keys_exhausted_alert()
        return None

    async def process_one_job(self, job: JobSchema):
        """
        Runs the full Jina -> AI -> DB update pipeline for a single job.
        """
        try:
            logger.info(f"Processing job: {job.id} ({job.title})")
            
            if job.source == "Wellfound" or job.source == "Indeed":
                logger.info("Job source is lever.co, jina will likely fail. Sending without metadata extraction.")
                self.db.update_job_status(job.id, "processed")
                alert_payload = {
                    "id": job.id,
                    "title": job.title,
                    "job_url": job.job_url,
                    "company": "",
                    "location": "",
                    "job_type": "",
                    "experience_required": "",
                    "salary_range": "",
                    "job_summary": "",
                    "tech_stack_must_have": [], 
                    "tech_stack_good_to_have": []
                }
                await self.send_job_alert_to_bot(alert_payload)
                return
                    
                
            # 1. Fetch content with Jina
            markdown_content = await self.get_jina_content(job.job_url)
            if not markdown_content:
                logger.warning(f"Failed to get Jina content. Marking job as 'failed'.")
                self.db.update_job_status(job.id, "failed")
                return
            
            markdown_content = self.truncate_jina_markdown(markdown_content)

            # 2. Extract data with AI
            extracted_data = await self.extract_details_with_ai(markdown_content)
            if not extracted_data:
                logger.warning(f"Failed to extract AI data. Marking job as 'failed'.")
                self.db.update_job_status(job.id, "failed")
                return

            # 3. Update the database with NEW, richer data
            
            tech_stack = extracted_data.get("tech_stack") or {}
            must_have_list = tech_stack.get("must_have") or []
            good_to_have_list = tech_stack.get("good_to_have") or []

            update_data = {
                # --- Core Fields ---
                "company": extracted_data.get("company_name") or job.company,
                "location": extracted_data.get("location"),
                "job_type": extracted_data.get("job_type"),
                "status": "processed", # Mark as ready to be sent
                
                # --- New Metadata Fields ---
                "job_summary": extracted_data.get("job_summary"),
                "experience_required": extracted_data.get("experience_required"),
                "salary_range": extracted_data.get("salary_range"),
                "tech_stack_must_have": must_have_list,
                "tech_stack_good_to_have": good_to_have_list
            }
            
            # This DB method needs to be able to update all these new fields
            self.db.update_job_details(job.id, update_data) 
            
            try:
                # This is the rich metadata for filtering searches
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
                
                # The text we embed is the full, clean markdown from Jina
                text_to_embed = markdown_content

                logger.info(f"Queueing vector storage for job: {job.id}...")
                await asyncio.to_thread(
                    self.vector_store.store_processed_data,
                    post_id=job.id,
                    text=text_to_embed,
                    metadata=vector_payload
                )
                
                logger.info(f"Vector storage successful for job: {job.id}")

            except Exception as e:
                logger.error(f"Failed to store vector embedding for job {job.id}: {e}", exc_info=True)
            
            logger.info(f"Successfully processed and updated job: {job.id}")
            
            alert_payload = {
                "id": job.id,
                "title": job.title,
                "job_url": job.job_url,
                "company": update_data["company"],
                "location": update_data["location"],
                "job_type": update_data["job_type"],
                "experience_required": update_data["experience_required"],
                "salary_range": update_data["salary_range"],
                "job_summary": update_data["job_summary"],
                "tech_stack_must_have": must_have_list, 
                "tech_stack_good_to_have": good_to_have_list
            }
            
            await self.send_job_alert_to_bot(alert_payload)

        except Exception as e:
            logger.error(f"Unhandled error processing job {job.id}: {e}", exc_info=True)
            # Ensure this method exists
            self.db.update_job_status(job.id, "failed")
            

    async def run_batch_once(self):
        """
        Main worker logic, using a robust "Locker-Processor Loop".
        1. Loop up to WORKER_BATCH_SIZE times.
        2. In each loop, get and lock *one* job.
        3. If a job is found, process it and then sleep for Jina.
        4. If no job is found, the queue is empty, so we stop.
        """
        logger.info("--- 👷 Starting Job Processor Batch ---")
        jobs_processed_this_run = 0
        try:
            # We will process *up to* WORKER_BATCH_SIZE jobs in this run
            for i in range(WORKER_BATCH_SIZE):
                logger.info(f"Batch capacity: {i+1}/{WORKER_BATCH_SIZE}")
                
                # 1. Atomically get and lock the *next best* job
                job = self.db.get_and_lock_pending_job() # Using the singular method
                
                if not job:
                    # No more pending jobs left in the queue
                    logger.info("No more pending jobs found. Batch complete.")
                    break # Exit the for-loop

                # 2. Process this one job.
                # This method has its own internal try/except to handle
                # Jina/AI failures and mark the job as 'failed'.
                await self.process_one_job(job)
                jobs_processed_this_run += 1
                
                # 3. Wait for Jina rate limit *after* processing
                logger.info(f"Waiting {JINA_REQUEST_DELAY_SECONDS}s for Jina rate limit...")
                await asyncio.sleep(JINA_REQUEST_DELAY_SECONDS)

            logger.info(f"--- 👷 Job Processor Batch Complete. Processed {jobs_processed_this_run} jobs. ---")

        except Exception as e:
            logger.error(f"Unhandled critical error in worker batch loop: {e}", exc_info=True)
        finally:
            logger.info("--- Job Processor run finished. ---")


async def main():
    """Main function to run the service in a continuous loop."""
    sleep_duration = 60 * 5 # Sleep for 5 minutes
    
    while True:
        try:
            async with JobWorkerService() as service:
                await service.run_batch_once()
        except Exception as e:
            logger.error(f"An unexpected error occurred in the main loop: {e}", exc_info=True)
        
        logger.info(f"Sleeping for {sleep_duration} seconds.")
        await asyncio.sleep(sleep_duration)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("AI job_worker service stopped by user.")