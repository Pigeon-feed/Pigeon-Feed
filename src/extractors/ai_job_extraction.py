import asyncio
import json
import time
import re
from typing import Optional, List, Dict, Any
from itertools import cycle

# --- NEW GEMINI SDK ---
from google import genai
from google.genai import types

from openai import AsyncOpenAI, RateLimitError

from src.notifier.bot_api_client import BotApiClient
from src.config import logger, Config

# --- CONFIGURATION & CONSTANTS ---
TIME_UNIT_REGEX = re.compile(r'(\d+(?:\.\d+)?)(s|m|h|d|ms)')
DEFAULT_COOLDOWN_SECONDS = 60.0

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

# B. JSON Schema (For Gemini Native Config)
GEMINI_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "company_name": {"type": "string", "nullable": True},
        "location": {"type": "string"},
        "job_type": {
            "type": "string",
            "nullable": True,
            "enum": ["Full-time", "Part-time", "Internship"]
        },
        "experience_required": {"type": "string", "nullable": True},
        "salary_range": {"type": "string", "nullable": True},
        "tech_stack_must_have": {"type": "array", "items": {"type": "string"}},
        "tech_stack_good_to_have": {"type": "array", "items": {"type": "string"}},
        "job_summary": {"type": "string", "nullable": True},
    },
    "required": [
        "company_name", "location", "job_type", "experience_required", 
        "salary_range", "tech_stack_must_have", "tech_stack_good_to_have", "job_summary"
    ],
}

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

# Simplified Gemini system prompt: only concise extraction instructions, no schema.
SYSTEM_PROMPT_GEMINI = """
You are an expert HR Data Extraction AI.
Extract structured job details from the provided job description text.

Instructions:
- Standardize location to 'Remote', 'Hybrid', or 'Onsite'. If specific cities are listed, use the city name (e.g. "Bangalore, India"). If 3 or more distinct cities are listed, return 'Multiple Locations'.
- job_type must be "Full-time", "Part-time", "Internship", or null.
- For experience_required: Extract literal numeric values like '1-3 years', '3+ years'. If no numbers, standardize as 'Entry-level', 'Mid-level', 'Senior-level', or 'Principal'. If not found, use null.
- salary_range: Extract the exact salary text found (e.g., '$120k - $160k', '₹12-18 LPA'). If multiple numbers exist, prioritize the one near [COMPENSATION] tag.
- tech_stack_must_have: Only strict requirements.
- tech_stack_good_to_have: Only nice-to-have or bonus technologies.
- job_summary: A concise 1-sentence summary of the role.
- Use null (not "N/A") for missing fields.
- Return only valid JSON.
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
        
        self._iterator = cycle(self.key_states)

    def get_next_client(self) -> Optional[GroqKeyState]:
        if not self.key_states: return None
        checks = 0
        while checks < len(self.key_states):
            key_state = next(self._iterator)
            if key_state.is_available:
                return key_state
            checks += 1
        return None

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


# --- GEMINI CLIENT FACTORY ---
def get_gemini_client() -> Optional[genai.Client]:
    api_key = Config.get_current_api_key()
    if not api_key:
        logger.info("No Gemini API key available", extra={"service": "JobExtractor", "status": "no_key"})
        return None
    return genai.Client(api_key=api_key)


# --- MAIN EXTRACTOR CLASS ---
class Extractor:
    async def extract_details_with_ai(self, filtered_text: str, job_id: str) -> Optional[dict]:
        start_time = time.time()
        
        logger.info("Starting AI job extraction", extra={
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

        # --- 1. GROQ POOL STRATEGY (LLAMA 3.1) ---
        attempts = 0
        max_groq_attempts = len(groq_pool.key_states) if groq_pool.key_states else 0
        
        while attempts < max_groq_attempts:
            key_state = groq_pool.get_next_client()
            
            if not key_state:
                wait_time = min((k.get_wait_time() for k in groq_pool.key_states), default=0)
                if wait_time < 10.0:
                    logger.info("All Groq keys busy, waiting", extra={"wait_time": round(wait_time, 2)})
                    await asyncio.sleep(wait_time)
                    continue
                else:
                    logger.warning("Groq keys exhausted, switching to Gemini", extra={"job_id": job_id})
                    break

            try:
                groq_attempt_start = time.time()
                chat_completion = await key_state.client.chat.completions.create(
                    messages=messages,
                    model="llama-3.1-8b-instant",
                    temperature=0.0,
                    response_format={"type": "json_object"},
                    max_tokens=4096,
                )

                groq_duration_ms = (time.time() - groq_attempt_start) * 1000
                input_tokens = 0
                output_tokens = 0
                if hasattr(chat_completion, 'usage') and chat_completion.usage:
                    input_tokens = chat_completion.usage.prompt_tokens or 0
                    output_tokens = chat_completion.usage.completion_tokens or 0

                logger.info("Groq extraction successful", extra={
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
            
            except Exception as e:
                logger.error(f"Groq error: {str(e)[:100]}", extra={"job_id": job_id})
                errors_collected.append(f"Groq {key_state.key_mask}: {str(e)[:50]}")
            
            attempts += 1

        # --- 2. GEMINI FALLBACK STRATEGY (NEW SDK) ---
        logger.warning("Switching to Gemini fallback", extra={"job_id": job_id})
        
        if not Config.GEMINI_API_KEYS:
            logger.error("No Gemini keys configured", extra={"job_id": job_id})
            if not groq_pool.key_states:
                bot_client.send_api_critical_alert("AI CONFIG MISSING", "No AI keys available.", "Check Config.")
            return None

        gemini_attempts = len(Config.GEMINI_API_KEYS)
        backoff = 5

        for i in range(gemini_attempts):
            try:
                client = get_gemini_client()
                if not client:
                    Config.switch_to_next_api_key()
                    continue

                gemini_attempt_start = time.time()
                
                # FIX: Concatenate system and user prompt as a single string for Gemini
                gemini_full_prompt = SYSTEM_PROMPT_GEMINI + "\n\n" + user_prompt

                response = await client.aio.models.generate_content(
                    model='gemini-flash-latest',
                    contents=gemini_full_prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        response_mime_type='application/json',
                        response_schema=GEMINI_JSON_SCHEMA,
                    )
                )
                
                result = json.loads(response.text)
                gemini_duration_ms = (time.time() - gemini_attempt_start) * 1000

                # Token Usage
                g_prompt_tok = 0
                g_comp_tok = 0
                if response.usage_metadata:
                    g_prompt_tok = response.usage_metadata.prompt_token_count
                    g_comp_tok = response.usage_metadata.candidates_token_count
                
                logger.info("Gemini extraction successful", extra={
                    "service": "JobExtractor",
                    "provider": "Gemini",
                    "attempt": i + 1,
                    "event_category": "content_extraction",
                    "duration_ms": gemini_duration_ms,
                    "tokens_prompt": g_prompt_tok,
                    "tokens_completion": g_comp_tok,
                    "tokens_total": g_prompt_tok + g_comp_tok,
                    "status": "success",
                    "job_id": job_id
                })
                return result

            except Exception as e:
                is_rate_limit = "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e)
                logger.warning("Gemini extraction failed", extra={
                    "service": "JobExtractor",
                    "provider": "Gemini",
                    "attempt": i + 1,
                    "is_rate_limit": is_rate_limit,
                    "error": str(e),
                    "job_id": job_id
                })
                errors_collected.append(f"Gemini-{i+1}: {'Rate Limit' if is_rate_limit else str(e)[:50]}")

                if is_rate_limit:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                
                Config.switch_to_next_api_key()

        # --- 3. FINAL CRITICAL ALERT ---
        duration_ms = (time.time() - start_time) * 1000
        logger.critical("All AI extraction strategies exhausted", extra={
            "service": "JobExtractor",
            "event_category": "content_extraction",
            "duration_ms": duration_ms,
            "status": "failed",
            "job_id": job_id
        })
        
        bot_client.send_api_critical_alert(
            title="ALL AI KEYS EXHAUSTED",
            error_details="\n".join(errors_collected[-10:]),
            action_required="Check Groq TPD / Add Gemini Keys."
        )
        return None