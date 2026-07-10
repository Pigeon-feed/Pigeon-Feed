import asyncio
import json
import time
import re
from typing import Optional, List, Dict, Any, Tuple

from openai import AsyncOpenAI, RateLimitError

from src.notifier.admin_alerts import BotApiClient
from src.config import logger, Config

# --- CONFIGURATION & CONSTANTS ---
TIME_UNIT_REGEX = re.compile(r'(\d+(?:\.\d+)?)(ms|s|m|h|d)')  # 'ms' before 'm'/'s' so "500ms" != 500 min
# Groq llama-3.1-8b-instant: 30 RPM per key = 1 request every 2 seconds
# Add small buffer for network variability
DEFAULT_COOLDOWN_SECONDS = 3.0

# --- 1. OPTIMIZED SCHEMAS ---

TS_SCHEMA = """
interface JobExtract {
  // The literal name of the company. Use null if not mentioned.
  company_name: string | null;

  // Standardize to 'Remote', 'Hybrid', 'Onsite'. 
  // If specific cities are listed, use the city name (e.g. "Bangalore, India"). 
  // IMPORTANT: If 3+ distinct cities are listed, must return 'Multiple Locations'.
  location: string;

  // The employment type.
  job_type: "Full-time" | "Part-time" | "Internship" | null;

  // Required years of experience. Extract literal numeric values like '1-3 years', '3+ years'. 
  // If no numbers, standardize: 'Entry-level', 'Mid-level', 'Senior-level', 'Principal'. 
  // If not found, use null.
  experience_required: string | null;

  // The exact salary text found (e.g., '$120k - $160k', '₹12-18 LPA').
  // If multiple numbers exist, prioritize the one near [COMPENSATION] tag.
  salary_range: string | null;

  // Mandatory technologies listed in requirements. Only strict requirements.
  tech_stack_must_have: string[];

  // Nice-to-have or bonus technologies.
  tech_stack_good_to_have: string[];

  // A concise 1-sentence summary of the role.
  job_summary: string | null;
}
"""

# --- SYSTEM PROMPT ---
SYSTEM_PROMPT_LLAMA = f"""
You are an expert HR Data Extraction AI.
Your input is a "Smart Filtered" text stream from a Job Description. 

Your Task: Extract structured job details into a valid JSON object that matches the TypeScript interface below.

RULES:
1. Return ONLY valid JSON.
2. Use `null` (not strings "N/A") for missing fields.
3. Follow the specific extraction rules in the comments below.

TYPESCRIPT DEFINITION:
{TS_SCHEMA}
"""


# --- 🛠️ HELPER: TIME PARSER ---
def parse_duration_string(duration_str: str) -> float:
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
    def __init__(self, client: AsyncOpenAI, key_mask: str):
        self.client = client
        self.key_mask = key_mask
        self.cooldown_until = 0.0

    @property
    def is_available(self):
        return time.time() > self.cooldown_until

    def set_cooldown(self, seconds: float):
        self.cooldown_until = time.time() + seconds + 2.0
    
    def get_wait_time(self) -> float:
        return max(0.0, self.cooldown_until - time.time())

class GroqClientPool:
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

    def get_best_available_key(self) -> Tuple[Optional[GroqKeyState], float]:
        """
        Returns the best key and required wait time.
        wait_time == 0.0 means the key is ready immediately.
        """
        if not self.key_states:
            return None, 0.0

        sorted_keys = sorted(self.key_states, key=lambda k: k.cooldown_until)
        best_key = sorted_keys[0]
        wait_time = best_key.get_wait_time()
        return best_key, wait_time

    def handle_rate_limit(self, key_state: GroqKeyState, error: RateLimitError):
        cooldown = DEFAULT_COOLDOWN_SECONDS
        headers = getattr(error.response, 'headers', {})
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
                "key_mask": key_state.key_mask,
                "cooldown_s": round(cooldown, 2),
            })
        else:
            match = re.search(r"try again in (\d+(?:\.\d+)?)s", str(error))
            if match: cooldown = float(match.group(1))
            logger.warning("Groq rate limited (no headers)", extra={
                "service": "JobExtractor",
                "key_mask": key_state.key_mask,
                "cooldown_s": round(cooldown, 2),
            })

        key_state.set_cooldown(cooldown)

    async def close_all(self):
        for ks in self.key_states: await ks.client.close()

# Initialize Global Pool
groq_pool = GroqClientPool(Config.GROQ_API_KEYS)


# --- MAIN EXTRACTOR CLASS ---
class Extractor:
    async def extract_details_with_ai(self, filtered_text: str, job_id: str) -> Optional[dict]:
        start_time = time.time()
        time_budget = 30.0
        
        logger.debug("Starting AI job extraction", extra={
            "service": "JobExtractor",
            "event_category": "content_extraction",
            "pipeline_stage": "extraction",
            "job_id": job_id
        })
        
        user_prompt = f"Job Posting Text:\n{filtered_text}"
        
        # Messages structure for Groq
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT_LLAMA},
            {"role": "user", "content": user_prompt},
        ]
                
        bot_client = BotApiClient()
        errors_collected = []

        # --- GROQ POOL STRATEGY (LLAMA 3.1) ---
        # Use a time budget instead of fixed attempt count so behavior is predictable.
        while (time.time() - start_time) < time_budget:
            key_state, wait_time = groq_pool.get_best_available_key()

            if not key_state:
                break

            if wait_time > 0:
                remaining_budget = time_budget - (time.time() - start_time)
                if wait_time > remaining_budget:
                    logger.warning("Shortest Groq wait exceeds remaining budget; aborting", extra={
                        "wait_time": round(wait_time, 2),
                        "remaining_budget": round(remaining_budget, 2),
                        "job_id": job_id,
                    })
                    break

                logger.info("All Groq keys cooling down, waiting for best key", extra={
                    "wait_time": round(wait_time, 2),
                    "remaining_budget": round(remaining_budget, 2),
                    "job_id": job_id,
                })
                await asyncio.sleep(wait_time)
                continue

            try:
                groq_attempt_start = time.time()
                chat_completion = await key_state.client.chat.completions.create(
                    messages=messages,
                    model="llama-3.1-8b-instant",
                    temperature=0.0,
                    response_format={"type": "json_object"},
                    max_completion_tokens=400,
                )

                groq_duration_ms = (time.time() - groq_attempt_start) * 1000
                input_tokens = 0
                output_tokens = 0
                if hasattr(chat_completion, 'usage') and chat_completion.usage:
                    input_tokens = chat_completion.usage.prompt_tokens or 0
                    output_tokens = chat_completion.usage.completion_tokens or 0

                logger.debug("Groq extraction successful", extra={
                    "service": "JobExtractor",
                    "provider": "Groq",
                    "key_mask": key_state.key_mask,
                    "event_category": "content_extraction",
                    "duration_ms": groq_duration_ms,
                    "status": "success",
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "tokens_total": input_tokens + output_tokens,
                    "job_id": job_id
                })

                raw_content = chat_completion.choices[0].message.content
                if "```" in raw_content:
                    raw_content = re.sub(r"```json|```", "", raw_content).strip()

                return json.loads(raw_content)

            except RateLimitError as e:
                groq_pool.handle_rate_limit(key_state, e)
                errors_collected.append(f"Groq {key_state.key_mask}: Rate Limit")
                logger.warning("Groq rate limited, retrying with next key", extra={
                    "key_mask": key_state.key_mask,
                    "job_id": job_id
                })
                continue

            except Exception as e:
                key_state.set_cooldown(5.0)
                logger.error(f"Groq error: {str(e)[:100]}", extra={"job_id": job_id})
                errors_collected.append(f"Groq {key_state.key_mask}: {str(e)[:50]}")
                continue

        # --- FINAL CRITICAL ALERT ---
        duration_ms = (time.time() - start_time) * 1000
        logger.critical("Groq extraction failed: time budget exhausted", extra={
            "service": "JobExtractor",
            "event_category": "content_extraction",
            "duration_ms": duration_ms,
            "status": "failed",
            "time_budget_s": time_budget,
            "job_id": job_id
        })

        bot_client.send_api_critical_alert(
            title="ALL GROQ KEYS EXHAUSTED",
            error_details="\n".join(errors_collected[-10:]),
            action_required="Check Groq API status or add more keys."
        )
        return None
