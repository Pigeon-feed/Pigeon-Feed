import asyncio
import json
import copy
import time
import re
from typing import Optional, List
from itertools import cycle

import google.generativeai as genai
from google.api_core import exceptions as gemini_exceptions
from openai import AsyncOpenAI, RateLimitError, APIError
from google.generativeai.types import GenerationConfig
from src.notifier.bot_api_client import BotApiClient
from src.config import logger, Config

# --- CONFIGURATION & CONSTANTS ---
# Regex to parse time strings like "14s", "5m30s", "12h"
TIME_UNIT_REGEX = re.compile(r'(\d+(?:\.\d+)?)(s|m|h|d|ms)')
DEFAULT_COOLDOWN_SECONDS = 60.0


# --- JSON SCHEMA  ---
AI_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "company_name": {
            "type": "string",
            "description": "The literal name of the company. Use 'null' if not mentioned.",
        },
        "location": {
            "type": "string",
            "description": "Standardize to 'Remote', 'Hybrid', 'Onsite'. If specific cities are listed, use the city name. If 3+ cities, use 'Multiple Locations'.",
        },
        "job_type": {
            "type": "string",
            "nullable": True,
            "enum": ["Full-time", "Part-time", "Internship"],
            "description": "The employment type.",
        },
        "experience_required": {
            "type": "string",
            "nullable": True,
            "description": "Required years of experience. Extract literal numeric values like '1-3 years', '3+ years', '5 years'. If no numbers, standardize levels: 'Entry-level', 'Mid-level', 'Senior-level', 'Principal'. If not found, use 'null'.",
        },
        "salary_range": {
            "type": "string",
            "nullable": True,
            "description": "The exact salary text found (e.g., '$120k - $160k').",
        },
        "tech_stack_must_have": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Mandatory technologies listed in requirements.",
        },
        "tech_stack_good_to_have": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Nice-to-have or bonus technologies.",
        },
        "job_summary": {
            "type": "string",
            "nullable": True,
            "description": "A concise 1-sentence summary of the role.",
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

SYSTEM_PROMPT = f"""
You are an expert HR Data Extraction AI.
Your input is a "Smart Filtered" text stream from a Job Description. 
It may contain tags like [COMPENSATION], [EXPERIENCE], or [JOB_META] to highlight key info.

Your Task: Extract structured job details into a valid JSON object.

SCHEMA Rules:
1. Return ONLY JSON. No markdown formatting (```json).
2. Use the JSON value `null` for missing fields (not the string "null" or "N/A").
3. **Salary**: Extract the exact text (e.g., "$120k-$150k", "₹12-18 LPA"). If multiple numbers exist, prioritize the one near [COMPENSATION].
4. **Experience**: Convert to a standardized string if possible (e.g., "3-5 years"). If only "Senior" is mentioned, use "Senior-level".
5. **Location**:
   - If "Remote" or "Work from home" is found -> "Remote".
   - If "Hybrid" is found -> "Hybrid".
   - Otherwise, extract the city/country (e.g., "Bangalore, India").
6. **Tech Stack**:
   - `tech_stack_must_have`: Only hard requirements.
   - `tech_stack_good_to_have`: Bonus/Preferred skills.

JSON SCHEMA:
{json.dumps(AI_JSON_SCHEMA)}
"""

USER_PROMPT_TEMPLATE = "Job Posting Text:\n{job_markdown}"


# --- 🛠️ HELPER: TIME PARSER ---
def parse_duration_string(duration_str: str) -> float:
    """Parses strings like '12.5s', '1m', '2h' into seconds."""
    if not duration_str: return 0.0
    total_seconds = 0.0
    matches = TIME_UNIT_REGEX.findall(duration_str)
    for value, unit in matches:
        try:
            val = float(value)
            if unit == 's': total_seconds += val
            elif unit == 'm': total_seconds += val * 60
            elif unit == 'h': total_seconds += val * 3600
            elif unit == 'd': total_seconds += val * 86400
            elif unit == 'ms': total_seconds += val / 1000
        except ValueError: continue
    return total_seconds


# --- 🚀 SMART GROQ MANAGER ---
class GroqKeyState:
    """Tracks the state of a single API Key."""
    def __init__(self, client: AsyncOpenAI, key_mask: str):
        self.client = client
        self.key_mask = key_mask
        self.cooldown_until = 0.0

    @property
    def is_available(self):
        return time.time() > self.cooldown_until

    def set_cooldown(self, seconds: float):
        # Add 2s jitter/buffer
        self.cooldown_until = time.time() + seconds + 2.0
    
    def get_wait_time(self) -> float:
        return max(0.0, self.cooldown_until - time.time())

class GroqClientPool:
    """Manages Groq clients with header-based rate limiting."""
    def __init__(self, api_keys: List[str]):
        self.key_states: List[GroqKeyState] = []
        self._iterator = None

        if not api_keys:
            logger.warning("No Groq API keys provided.")
            return

        logger.info("Initializing Groq client pool", extra={"service": "JobExtractor", "event_category": "initialization", "provider": "Groq", "key_count": len(api_keys)})
        for i, key in enumerate(api_keys):
            client = AsyncOpenAI(
                api_key=key, base_url="https://api.groq.com/openai/v1", max_retries=0
            )
            mask = f"...{key[-4:]}" if len(key) > 4 else f"Key-{i+1}"
            self.key_states.append(GroqKeyState(client, mask))
        
        self._iterator = cycle(self.key_states)

    def get_next_client(self) -> Optional[GroqKeyState]:
        """Returns the next AVAILABLE client or None if all are busy."""
        if not self.key_states: return None
        
        checks = 0
        while checks < len(self.key_states):
            key_state = next(self._iterator)
            if key_state.is_available:
                return key_state
            checks += 1
        return None

    def handle_rate_limit(self, key_state: GroqKeyState, error: RateLimitError):
        """Parses headers to set precise cooldown."""
        cooldown = DEFAULT_COOLDOWN_SECONDS
        headers = getattr(error.response, 'headers', {})
        
        # Extract headers
        retry_after = headers.get('retry-after')
        reset_req = headers.get('x-ratelimit-reset-requests')
        reset_tok = headers.get('x-ratelimit-reset-tokens')

        times = []
        if retry_after: 
            try: times.append(float(retry_after))
            except: pass
        if reset_req: times.append(parse_duration_string(reset_req))
        if reset_tok: times.append(parse_duration_string(reset_tok))

        if times:
            cooldown = max(times)
            logger.warning("Groq rate limited (headers)", extra={
                "service": "JobExtractor",
                "event_category": "content_extraction",
                "provider": "Groq",
                "key_mask": key_state.key_mask,
                "cooldown_s": round(cooldown, 2),
                "reset_req": reset_req,
                "reset_tok": reset_tok,
            })
        else:
            # Fallback regex on error message
            match = re.search(r"try again in (\d+(?:\.\d+)?)s", str(error))
            if match: cooldown = float(match.group(1))
            logger.warning("Groq rate limited (no headers)", extra={
                "service": "JobExtractor",
                "event_category": "content_extraction",
                "provider": "Groq",
                "key_mask": key_state.key_mask,
                "cooldown_s": round(cooldown, 2),
            })

        key_state.set_cooldown(cooldown)

    async def close_all(self):
        for ks in self.key_states: await ks.client.close()

# Initialize Global Pool
groq_pool = GroqClientPool(Config.GROQ_API_KEYS)


# --- GEMINI CONFIGURATION ---
def configure_gemini_model():
    """Configures Gemini with safe schema."""
    try:
        api_key = Config.get_current_api_key()
        if not api_key: 
            logger.info("No Gemini API key available for configuration", extra={"service": "JobExtractor", "event_category": "initialization", "status": "no_key"})
            return None
            
        genai.configure(api_key=api_key)
        
        # Deep copy and fix schema
        schema = copy.deepcopy(AI_JSON_SCHEMA)
        if "job_type" in schema["properties"]:
            p = schema["properties"]["job_type"]
            if "enum" in p: p["enum"] = [x for x in p["enum"] if x]
        
        for v in schema["properties"].values():
            if v.get("type") == "string": v["nullable"] = True

        model = genai.GenerativeModel(
            model_name="gemini-2.0-flash-lite",
            generation_config=GenerationConfig(
                temperature=0.0, response_mime_type="application/json", response_schema=schema
            )
        )
        return model
    except Exception as e:
        logger.exception("Gemini configuration failed", extra={"service": "JobExtractor", "event_category": "initialization", "error_type": type(e).__name__, "error_details": str(e)})
        return None

gemini_model = configure_gemini_model()


# --- MAIN EXTRACTOR CLASS ---
class Extractor:
    async def extract_details_with_ai(self, filtered_text: str, job_id: str) -> Optional[dict]:
        start_time = time.time()
        global gemini_model
        
        logger.info("Starting AI job extraction", extra={
            "service": "JobExtractor",
            "event_category": "content_extraction",
            "pipeline_stage": "extraction",
            "job_id": job_id
        })
        
        # UPDATED: Match the new template key
        user_prompt = USER_PROMPT_TEMPLATE.format(job_text=filtered_text)
        
        bot_client = BotApiClient()
        errors_collected = []

        # --- 1. GROQ POOL STRATEGY ---
        attempts = 0
        max_groq_attempts = len(groq_pool.key_states) if groq_pool.key_states else 0
        
        while attempts < max_groq_attempts:
            key_state = groq_pool.get_next_client()
            
            if not key_state:
                wait_time = min((k.get_wait_time() for k in groq_pool.key_states), default=0)
                if wait_time < 10.0:
                    logger.info("All Groq keys busy, waiting for availability", extra={
                        "service": "JobExtractor",
                        "wait_time_seconds": round(wait_time, 2),
                        "event_category": "content_extraction",
                        "job_id": job_id
                    })
                    await asyncio.sleep(wait_time)
                    continue
                else:
                    logger.warning("All Groq keys on long cooldown, switching to Gemini", extra={
                        "service": "JobExtractor",
                        "wait_time_seconds": round(wait_time, 1),
                        "event_category": "content_extraction",
                        "job_id": job_id
                    })
                    break

            try:
                groq_attempt_start = time.time()
                chat_completion = await key_state.client.chat.completions.create(
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                    model="llama-3.1-8b-instant",
                    temperature=0.0,
                    response_format={"type": "json_object"},
                    max_tokens=4096,
                )
                groq_duration_ms = (time.time() - groq_attempt_start) * 1000
                logger.info("Groq extraction successful", extra={
                    "service": "JobExtractor",
                    "provider": "Groq",
                    "key_mask": key_state.key_mask,
                    "event_category": "content_extraction",
                    "pipeline_stage": "extraction",
                    "duration_ms": groq_duration_ms,
                    "status": "success",
                    "job_id": job_id
                })
                
                # SAFETY: Llama sometimes returns markdown code blocks despite instructions
                raw_content = chat_completion.choices[0].message.content
                if "```" in raw_content:
                    raw_content = re.sub(r"```json|```", "", raw_content).strip()
                    
                return json.loads(raw_content)

            except RateLimitError as e:
                groq_pool.handle_rate_limit(key_state, e)
                logger.warning("Groq rate limit hit", extra={
                    "service": "JobExtractor",
                    "provider": "Groq",
                    "key_mask": key_state.key_mask,
                    "event_category": "content_extraction",
                    "status": "rate_limited",
                    "job_id": job_id
                })
                errors_collected.append(f"Groq {key_state.key_mask}: Rate Limit (429)")

            except Exception as e:
                logger.error("Groq extraction failed", extra={
                    "service": "JobExtractor",
                    "provider": "Groq",
                    "key_mask": key_state.key_mask,
                    "error": str(e)[:100],
                    "event_category": "content_extraction",
                    "status": "failed",
                    "job_id": job_id
                })
                errors_collected.append(f"Groq {key_state.key_mask}: {str(e)[:50]}")
            
            attempts += 1

        # --- 2. GEMINI FALLBACK STRATEGY ---
        logger.warning("Switching to Gemini fallback", extra={
            "service": "JobExtractor",
            "event_category": "content_extraction",
            "pipeline_stage": "extraction",
            "job_id": job_id
        })
        
        if not Config.GEMINI_API_KEYS:
            logger.error("No Gemini keys configured", extra={
                "service": "JobExtractor",
                "event_category": "content_extraction",
                "status": "failed",
                "job_id": job_id
            })
            if not groq_pool.key_states: 
                bot_client.send_api_critical_alert("AI CONFIG MISSING", "No Groq or Gemini keys available.", "Check Config.")
            return None

        gemini_attempts = len(Config.GEMINI_API_KEYS)
        backoff = 5

        for i in range(gemini_attempts):
            try:
                if not gemini_model: gemini_model = configure_gemini_model()
                if not gemini_model:
                    Config.switch_to_next_api_key()
                    continue

                gemini_attempt_start = time.time()
                # Gemini 2.0 Flash is natively robust with JSON schema
                response = await gemini_model.generate_content_async(user_prompt)
                
                # SAFETY: Handle cases where Gemini returns empty text
                if not response.parts:
                    raise ValueError("Gemini returned empty response")
                    
                result = json.loads(response.text)
                gemini_duration_ms = (time.time() - gemini_attempt_start) * 1000
                
                # Sanity check
                if not result.get("company_name") and not result.get("job_summary"): 
                    logger.warning("Gemini returned empty/invalid JSON structure", extra={
                        "service": "JobExtractor",
                        "provider": "Gemini",
                        "attempt": i + 1,
                        "event_category": "content_extraction",
                        "job_id": job_id
                    })
                    # Don't raise, just let it pass as "null" result, or retry if critical
                
                logger.info("Gemini extraction successful", extra={
                    "service": "JobExtractor",
                    "provider": "Gemini",
                    "attempt": i + 1,
                    "event_category": "content_extraction",
                    "pipeline_stage": "extraction",
                    "duration_ms": gemini_duration_ms,
                    "status": "success",
                    "job_id": job_id
                })
                return result

            except Exception as e:
                is_rate_limit = "429" in str(e) or isinstance(e, gemini_exceptions.ResourceExhausted)
                logger.warning("Gemini extraction failed", extra={
                    "service": "JobExtractor",
                    "provider": "Gemini",
                    "attempt": i + 1,
                    "is_rate_limit": is_rate_limit,
                    "error": str(e)[:100],
                    "event_category": "content_extraction",
                    "status": "rate_limited" if is_rate_limit else "failed",
                    "job_id": job_id
                })
                errors_collected.append(f"Gemini-{i+1}: {'Rate Limit' if is_rate_limit else str(e)[:100]}")

                if is_rate_limit:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                
                Config.switch_to_next_api_key()
                gemini_model = configure_gemini_model()

        # --- 3. FINAL CRITICAL ALERT ---
        duration_ms = (time.time() - start_time) * 1000
        logger.critical("All AI extraction strategies exhausted", extra={
            "service": "JobExtractor",
            "event_category": "content_extraction",
            "pipeline_stage": "extraction",
            "duration_ms": duration_ms,
            "status": "failed",
            "errors_count": len(errors_collected),
            "job_id": job_id
        })
        
        bot_client.send_api_critical_alert(
            title="ALL AI KEYS EXHAUSTED",
            error_details="\n".join(errors_collected[-10:]),
            action_required="1. Check Groq usage (TPD limits).\n2. Add new Gemini keys."
        )
        return None