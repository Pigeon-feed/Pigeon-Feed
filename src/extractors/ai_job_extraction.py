import asyncio
import json
import copy  # Moved to top level for better performance
from typing import Optional, List
from itertools import cycle  # The magic tool for infinite rotation

import google.generativeai as genai
from google.api_core import exceptions as gemini_exceptions
from openai import AsyncOpenAI, RateLimitError, APIError
from google.generativeai.types import GenerationConfig
from src.config import Config
from src.logging_config import get_category_logger

# Use a category logger for ai logs
logger = get_category_logger("ai")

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


# --- JSON SCHEMA ---
AI_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "company_name": {
            "type": "string",
            "description": "The name of the company hiring. Must be extracted literally. If not found, use 'null'.",
        },
        "location": {
            "type": "string",
            "description": "Job location. CRITICAL: Standardize the output. 'Remote', 'Hybrid', 'Onsite'. If a city is given (e.g., 'Bengaluru'), use that. If multiple cities, use 'Multiple Locations'. If not found, use 'null'.",
        },
        "job_type": {
            "type": "string",
            "nullable": True,
            "description": "The main employment type. CRITICAL: Standardize to 'Full-time', 'Part-time', or 'Internship'. If not found, use 'null'.",
            "enum": ["Full-time", "Part-time", "Internship"],
        },
        "experience_required": {
            "type": "string",
            "nullable": True,
            "description": "Required years of experience. Extract literal numeric values like '1-3 years', '3+ years', '5 years'. If no numbers, standardize levels: 'Entry-level', 'Mid-level', 'Senior-level', 'Principal'. If not found, use 'null'.",
        },
        "salary_range": {
            "type": "string",
            "nullable": True,
            "description": "Extracted salary, e.g., '$120k - $140k', 'Up to ₹20 LPA'. Use 'null' if not mentioned.",
        },
        "tech_stack_must_have": {
            "type": "array",
            "description": "List of REQUIRED, 'must-have', or MANDATORY technologies (e.g., from 'Qualifications' or 'Required Tools' sections). Use an empty array [] if none.",
            "items": {"type": "string"},
        },
        "tech_stack_good_to_have": {
            "type": "array",
            "description": "List of PREFERRED, 'nice-to-have', or 'Bonus skills' technologies. Use an empty array [] if none.",
            "items": {"type": "string"},
        },
        "job_summary": {
            "type": "string",
            "nullable": True,
            "description": "A very concise 1-2 SENTENCE summary of the role's core responsibility. If not possible, use 'null'.",
        },
    },
    "required": [
        "company_name",
        "location",
        "job_type",
        "experience_required",
        "salary_range",
        "tech_stack_must_have",
        "tech_stack_good_to_have",
        "job_summary",
    ],
}

# --- SYSTEM PROMPT ---
SYSTEM_PROMPT = f"""
You are an expert data extraction bot. Your sole purpose is to extract information from a job posting and return it as a single, minified JSON object.

**ABSOLUTE RULES:**
1.  **JSON ONLY:** Your entire response MUST be ONLY the JSON object. No commentary, no "Here is the JSON:", no markdown ` ```json ` wrappers.
2.  **SCHEMA ADHERENCE:** You MUST follow this JSON schema:
    ```json
    {json.dumps(AI_JSON_SCHEMA, indent=2)}
    ```
3.  **NULL IS MANDATORY:** For any field where you cannot find a value, you MUST use the JSON `null` value (not the string "null"). For array fields, use an empty array `[]`.
4.  **NO GUESSING:** Extract data EXACTLY as it appears, unless the schema description explicitly asks you to standardize.
5.  **STANDARDIZATION:**
    * `location`: Standardize common terms to 'Remote', 'Hybrid', 'Onsite'. Otherwise, use the literal city or 'Multiple Locations'.
    * `job_type`: Standardize to 'Full-time', 'Part-time', or 'Internship'.
    * `experience_required`: Prefer numeric ranges ('3-5 years'). If none, standardize levels ('Senior-level', 'Entry-level').
"""

USER_PROMPT_TEMPLATE = """
Here is the job posting text. Extract the data according to the rules and schema.

---
Job Posting Text:
{job_markdown}
---
"""


# --- 🚀 NEW CLASS: GROQ CLIENT POOL ---
class GroqClientPool:
    """
    Maintains a pool of persistent AsyncOpenAI clients.
    Uses itertools.cycle for efficient, thread-safe round-robin rotation.
    """

    def __init__(self, api_keys: List[str]):
        self.clients: List[AsyncOpenAI] = []

        if not api_keys:
            logger.warning("No Groq API keys provided. Client pool is empty.")
            self._cycle = None
            return

        logger.info(f"⚡ Initializing Groq Client Pool with {len(api_keys)} keys...")

        for key in api_keys:
            # We instantiate the client ONCE.
            # max_retries=0 ensures we fail FAST if a key is bad,
            # allowing the loop to immediately pick the next client.
            client = AsyncOpenAI(
                api_key=key, base_url="https://api.groq.com/openai/v1",
                max_retries=0
            )
            self.clients.append(client)

        # Create an infinite iterator that cycles through clients: [C1, C2, C3, C1, C2...]
        self._cycle = cycle(self.clients)

    def get_next_client(self) -> Optional[AsyncOpenAI]:
        """Returns the next client in the rotation."""
        if not self.clients or self._cycle is None:
            return None
        return next(self._cycle)

    async def close_all(self):
        """Gracefully close all persistent connections."""
        for client in self.clients:
            await client.close()


# --- INITIALIZATION ---

# 1. Initialize Groq Pool (Global)
groq_pool = GroqClientPool(Config.GROQ_API_KEYS)


# 2. Configure Gemini (Global)
def configure_gemini_model():
    """Configures and returns the Gemini GenerativeModel."""
    try:
        api_key = Config.get_current_api_key()
        if not api_key:
            logger.error("No Gemini API Key available for configuration.")
            return None
        genai.configure(api_key=api_key)

        # Deep copy and fix nested fields
        gemini_schema_safe = copy.deepcopy(AI_JSON_SCHEMA)

        if "enum" in gemini_schema_safe["properties"]["job_type"]:
            gemini_schema_safe["properties"]["job_type"]["enum"] = [
                v
                for v in gemini_schema_safe["properties"]["job_type"]["enum"]
                if v is not None
            ]

        # Ensure all string types are marked as nullable
        for key, value in gemini_schema_safe["properties"].items():
            if value["type"] == "string" and "nullable" not in value:
                value["nullable"] = True

        generation_config = GenerationConfig(
            temperature=0.0,
            top_p=1,
            top_k=1,
            max_output_tokens=4096,
            response_mime_type="application/json",
            response_schema=gemini_schema_safe,
        )
        model = genai.GenerativeModel(
            model_name="gemini-2.0-flash-lite", generation_config=generation_config
        )
        return model
    except Exception as e:
        logger.error(f"Failed to configure AI model: {e}", exc_info=True)
        return None


gemini_model = configure_gemini_model()


class Extractor:
    """Handles data extraction using AI models."""

    async def extract_details_with_ai(self, markdown_content: str) -> Optional[dict]:
        """
        Extracts job details using AI (Groq Pool primary, Gemini fallback).
        """
        global gemini_model
        user_prompt = USER_PROMPT_TEMPLATE.format(job_markdown=markdown_content)

        # --- 1. PRIMARY STRATEGY: GROQ POOL ---
        if groq_pool.clients:
            # We limit attempts to the number of keys we have.
            # If all keys fail once, we move to fallback.
            max_attempts = len(groq_pool.clients)

            for attempt in range(max_attempts):
                # Get next pre-connected client from the cycle
                client = groq_pool.get_next_client()

                try:
                    # No handshake delay here!
                    chat_completion = await client.chat.completions.create(
                        messages=[
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user_prompt},
                        ],
                        model="llama-3.1-8b-instant",
                        temperature=0.0,
                        response_format={"type": "json_object"},
                    )

                    response_text = chat_completion.choices[0].message.content
                    json_response = json.loads(response_text)

                    if json_response.get("company_name") is None:
                        raise Exception(
                            "Groq sanity check failed: company_name is null"
                        )

                    logger.info("✅ AI extraction successful (Groq).")
                    return json_response

                except (RateLimitError, APIError) as e:
                    # Just log and continue loop. The 'cycle' iterator ensures
                    # the next iteration gets the next client automatically.
                    logger.warning(
                        f"Groq Client (Key #{attempt + 1}) Rate Limit/Error: {e}"
                    )

                    if attempt == max_attempts - 1:
                        logger.error("All Groq clients in pool exhausted.")
                        BotApiClient().send_groq_api_key_failed_alert()

                except Exception as e:
                    logger.error(f"Unexpected Groq error: {e}", exc_info=True)
                    # Break immediately for non-API errors (e.g., parsing issues)
                    break
        else:
            logger.warning("No Groq clients available in pool.")

        # --- 2. FALLBACK STRATEGY: GEMINI WITH KEY ROTATION ---
        logger.warning("Falling back to Gemini...")

        if not Config.GEMINI_API_KEYS:
            logger.error("No Gemini API keys configured for fallback. Aborting.")
            return None

        max_gemini_retries = len(Config.GEMINI_API_KEYS)
        backoff_delay = 20

        for attempt in range(max_gemini_retries):
            try:
                if not gemini_model:
                    gemini_model = configure_gemini_model()
                    if not gemini_model:
                        break

                response = await gemini_model.generate_content_async(user_prompt)
                json_response = json.loads(response.text)

                if json_response.get("company_name") is None:
                    raise Exception("Gemini failed sanity check: company_name is null")

                logger.info("✅ AI extraction successful (Gemini Fallback).")
                return json_response

            except gemini_exceptions.ResourceExhausted:
                logger.warning("Gemini API key rate limit hit (429).")
                if attempt >= max_gemini_retries - 1:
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

        logger.error("All fallback attempts with Gemini failed.")
        BotApiClient().send_all_api_keys_exhausted_alert()
        return None
