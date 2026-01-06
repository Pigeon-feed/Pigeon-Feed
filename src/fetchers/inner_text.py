import asyncio
import time
from typing import Optional
import aiohttp
import re
from src.config import logger, Config


class Fetcher:
    """Handles fetching of web content."""

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    async def get_jina_content(self, url: str, job_id: str) -> Optional[str]:
        """
        Fetches clean, reader-friendly text from Jina AI.

        Args:
            url: Job posting URL

        Returns:
            text content or None if failed
        """
        start_time = time.time()
        jina_reader_url = f"https://r.jina.ai/{url}"
        headers = {
            "X-Return-Format": "text",
            "X-Timeout": "60",
        }

        logger.info("Fetching content from Jina", extra={
            "url": url,
            "event_category": "content_fetch",
            "pipeline_stage": "fetch",
            "job_id": job_id,
        })
        try:
            async with self.session.get(
                jina_reader_url, timeout=60, headers=headers
            ) as response:
                if response.status == 200:
                    content = await response.text()
                    duration_ms = (time.time() - start_time) * 1000
                    logger.info("Jina content fetched successfully", extra={
                        "url": url,
                        "event_category": "content_fetch",
                        "pipeline_stage": "fetch",
                        "duration_ms": duration_ms,
                        "status": "success",
                        "job_id": job_id,
                    })
                    return content
                else:
                    duration_ms = (time.time() - start_time) * 1000
                    logger.error("Jina request failed", extra={
                        "url": url,
                        "status_code": response.status,
                        "event_category": "content_fetch",
                        "pipeline_stage": "fetch",
                        "duration_ms": duration_ms,
                        "status": "failed",
                        "job_id": job_id,
                    })
                    return None
        except asyncio.TimeoutError:
            duration_ms = (time.time() - start_time) * 1000
            logger.error("Jina request timed out", extra={
                "url": url,
                "event_category": "content_fetch",
                "pipeline_stage": "fetch",
                "duration_ms": duration_ms,
                "status": "timeout",
                "job_id": job_id,
            })
            return None
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Error fetching from Jina", extra={
                "url": url,
                "event_category": "content_fetch",
                "pipeline_stage": "fetch",
                "duration_ms": duration_ms,
                "status": "failed",
                "job_id": job_id,
            })
            return None

    async def get_icims_indeed_content(self, job_url: str, job_id: str) -> Optional[str]:
        """
        Fetches job text from 'Pigeon Claw' with Cold Start handling & Authentication.
        """
        start_time = time.time()
        api_url = Config.PIGEON_CLAW_API_URL + "/scrape"
        
        # 1. Security Header
        headers = {
            "Content-Type": "application/json",
            "X-API-KEY": Config.PIGEON_CLAW_API_KEY
        }

        payload = {"url": job_url, "job_id": job_id}
        
        # 2. Retry Logic for Cold Starts (Render wake-up)
        max_retries = 3
        base_timeout = 60
        
        for attempt in range(max_retries):
            try:
                # Increase timeout slightly on retries in case it's just slow
                current_timeout = base_timeout + (attempt * 10)
                
                async with self.session.post(api_url, json=payload, headers=headers, timeout=current_timeout) as response:
                    
                    # Success
                    if response.status == 200:
                        data = await response.json()
                        duration_ms = (time.time() - start_time) * 1000
                        logger.info("Pigeon Claw content fetched successfully", extra={
                            "job_url": job_url,
                            "attempt": attempt + 1,
                            "event_category": "content_fetch",
                            "pipeline_stage": "fetch",
                            "duration_ms": duration_ms,
                            "status": "success",
                            "job_id": job_id,
                        })
                        return data.get("content") # The API returns {"content": "..."}
                    
                    # Auth Error - Don't retry, just fail
                    elif response.status == 401:
                        duration_ms = (time.time() - start_time) * 1000
                        logger.error("Pigeon Claw API key rejected", extra={
                            "job_url": job_url,
                            "event_category": "content_fetch",
                            "pipeline_stage": "fetch",
                            "duration_ms": duration_ms,
                            "status": "auth_failed",
                            "job_id": job_id,
                        })
                        return None

                    # Server Error (500) or Gateway Timeout (504 - common during cold start)
                    elif response.status in [500, 502, 503, 504]:
                        logger.warning("Pigeon Claw waking up or error, retrying", extra={
                            "job_url": job_url,
                            "status_code": response.status,
                            "attempt": attempt + 1,
                            "max_retries": max_retries,
                            "event_category": "content_fetch",
                            "pipeline_stage": "fetch",
                            "job_id": job_id,
                        })
                        await asyncio.sleep(5 * (attempt + 1)) # Wait 5s, then 10s...
                        continue
                    
                    else:
                        duration_ms = (time.time() - start_time) * 1000
                        logger.error("Pigeon Claw scrape API failed", extra={
                            "job_url": job_url,
                            "status_code": response.status,
                            "event_category": "content_fetch",
                            "pipeline_stage": "fetch",
                            "duration_ms": duration_ms,
                            "status": "failed",
                            "job_id": job_id,
                        })
                        return None

            except asyncio.TimeoutError:
                logger.warning("Pigeon Claw timeout, likely cold start", extra={
                    "job_url": job_url,
                    "attempt": attempt + 1,
                    "max_retries": max_retries,
                    "event_category": "content_fetch",
                    "pipeline_stage": "fetch",
                    "job_id": job_id,
                })
                # If it was a timeout, the server might be up now, so retry quickly
                await asyncio.sleep(2)
                
            except Exception as e:
                logger.error("Connection error to Pigeon Claw", extra={
                    "job_url": job_url,
                    "error": str(e),
                    "attempt": attempt + 1,
                    "event_category": "content_fetch",
                    "pipeline_stage": "fetch",
                    "job_id": job_id,
                })
                await asyncio.sleep(2)

        duration_ms = (time.time() - start_time) * 1000
        logger.error("Failed to fetch from Pigeon Claw after retries", extra={
            "job_url": job_url,
            "max_retries": max_retries,
            "event_category": "content_fetch",
            "pipeline_stage": "fetch",
            "duration_ms": duration_ms,
            "status": "failed",
            "job_id": job_id,
        })
        return None

    @staticmethod
    def parse_wellfound_job(job) -> dict:
        """
        Parses Wellfound job titles to extract Role, Company, Location, and Experience.
        Returns a dict designed to merge into your alert_payload.
        """
        raw_title = getattr(job, "title", "")
        
        # Initialize result dictionary with defaults
        # We default company to the job object's existing company if available
        parsed = {
            "clean_title": raw_title,
            "extracted_company": getattr(job, "company", "") or "",
            "extracted_location": "Remote" if "remote" in raw_title.lower() else "", 
            "experience_level": None
        }

        # --- 1. PRE-PROCESSING ---
        clean_string = re.sub(r"\s*[-|•]\s*Wellfound$", "", raw_title, flags=re.IGNORECASE)
        clean_string = re.sub(r"\s*[-|•]\s*AngelList$", "", clean_string, flags=re.IGNORECASE)

        # --- 2. STRUCTURAL EXTRACTION ---
        # Pattern A: "Role at Company • Location" or "Role at Company | Location"
        # We look for " at " as the anchor.
        # Group 1: Role
        # Group 2: Company
        # Group 3: Location (Optional, separated by • or | or -)
        pattern_at = r"^(.*?)\s+at\s+(.*?)(?:\s+[•|\-]\s+(.*))?$"
        
        match = re.search(pattern_at, clean_string, re.IGNORECASE)

        if match:
            parsed["clean_title"] = match.group(1).strip()
            parsed["extracted_company"] = match.group(2).strip()
            
            # If a location part exists, capture it
            if match.group(3):
                # Sometimes location has extra separators like "San Francisco • Remote"
                # We keep the whole string as it contains useful info
                parsed["extracted_location"] = match.group(3).strip()
                
        else:
            # Pattern B: No " at " found (e.g., "Role • Location")
            # We try to split by the primary delimiters • or |
            parts = re.split(r"\s+[•|]\s+", clean_string)
            
            if len(parts) >= 2:
                parsed["clean_title"] = parts[0].strip()
                # Assume the last part is the location if we didn't find a company
                parsed["extracted_location"] = parts[-1].strip()

        # --- 3. EXPERIENCE LEVEL LOGIC ---
        # Analyze the cleaned role title
        title_lower = parsed["clean_title"].lower()

        # Priority 1: Senior / Leadership (High confidence keywords)
        # Added "founding", "staff", "head" based on your samples
        if any(k in title_lower for k in ("senior", "lead", "principal", "architect", "manager", "head", "founding", "staff", "vp", "director")):
            parsed["experience_level"] = "Senior Level" # Maps to (5.0, 100.0)

        # Priority 2: Entry / Intern
        elif any(k in title_lower for k in ("intern", "fresher", "entry level", "graduate", "unpaid", "trainee")):
            parsed["experience_level"] = "Entry Level" # Maps to (0.0, 1.0)

        # Priority 3: Mid Level
        elif any(k in title_lower for k in ("mid", "intermediate", "sde ii", "level 2", "ii")):
            parsed["experience_level"] = "Mid Level" # Maps to (2.0, 5.0)

        # Fallback: If generic "Developer" or no keywords, keep as None (JSON null) as requested
        
        return parsed


# Example usage:
if __name__ == "__main__":
    async def main():
        async with aiohttp.ClientSession() as session:
            fetcher = Fetcher(session)
            url = "https://job-boards.greenhouse.io/mfsgtechnologiesindia/jobs/4991339008"
            content = await fetcher.get_jina_content(url)
            if content:
                print("Fetched Content:")
                print(content)
            else:
                print("Failed to fetch content.")

    asyncio.run(main())
