import aiohttp
import asyncio
import feedparser
import hashlib
import re
import time
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urlunparse, parse_qs, urlencode
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, field
from datetime import datetime, timezone
from dateutil.parser import isoparse
from src.config import logger
from src.database.schemas import JobSchema, RssFeedSchema

# --- HELPER / CLEANER FUNCTIONS ---

def clean_remove_apply(url: str) -> str:
    """
    Removes '/apply' or '/application' suffixes and strips query params.
    Used for Workday, Breezy, etc.
    """
    try:
        parsed = urlparse(url)
        # Remove trailing slash for consistency before regex
        path = parsed.path.rstrip("/")
        # Remove /apply or /people/apply etc.
        clean_path = re.sub(r"/(apply|application|apply/.*)$", "", path, flags=re.IGNORECASE)
        
        return urlunparse((parsed.scheme, parsed.netloc, clean_path, "", "", ""))
    except Exception:
        return url

def clean_lever_url(url: str) -> str:
    """
    Optimized: Extracts Company and JobID using Regex.
    Pattern: /company-slug/job-uuid
    """
    try:
        parsed = urlparse(url)
        # Matches /company-name/uuid (UUID is usually hex or alphanumeric with dashes)
        # We capture the first two segments.
        match = re.search(r"^/([^/]+)/([a-zA-Z0-9-]+)", parsed.path)
        if match:
            return urlunparse((parsed.scheme, parsed.netloc, f"/{match.group(1)}/{match.group(2)}", "", "", ""))
        return url
    except Exception:
        return url
    
def clean_icims_url(url: str) -> str:
    """
    iCIMS: 
    1. Cleans to base path /jobs/<id>/<slug>/job
    2. Appends specific browser-emulation query params.
    """
    try:
        parsed = urlparse(url)
        # Regex to capture up to /job (ignoring trailing slash or query)
        match = re.search(r"(/jobs/\d+/[^/]+/job)", parsed.path)
        if match:
            clean_path = match.group(1)
            # Default browser params as requested
            params = {
                "mobile": "false",
                "width": "1200", # Generalized width
                "height": "500",
                "bga": "true",
                "needsRedirect": "false",
                "jan1offset": "330",
                "jun1offset": "330"
            }
            new_query = urlencode(params)
            return urlunparse((parsed.scheme, parsed.netloc, clean_path, "", new_query, ""))
        return url
    except Exception:
        return url

def clean_indeed_url(url: str) -> str:
    """
    Indeed: Extracts 'jk' or 'vjk' ID and forces structure: /viewjob?jk=<ID>
    This handles cases where the job ID is buried in a search URL.
    """
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        
        # Check for 'jk' or 'vjk' (vjk usually maps to jk in viewjob)
        job_key = None
        if "jk" in qs:
            job_key = qs["jk"][0]
        elif "vjk" in qs:
            job_key = qs["vjk"][0]
            
        if job_key:
            # Reconstruct completely new URL
            new_query = urlencode({"jk": job_key})
            return urlunparse((parsed.scheme, parsed.netloc, "/viewjob", "", new_query, ""))
            
        return url
    except Exception:
        return url

def clean_oracle_url(url: str) -> str:
    """
    Oracle: Truncates everything after the job ID.
    Format: .../sites/<site_id>/job/<job_id>
    """
    try:
        parsed = urlparse(url)
        # Match up to /job/<digits>
        match = re.search(r"(.*?/job/\d+)", parsed.path)
        if match:
            return urlunparse((parsed.scheme, parsed.netloc, match.group(1), "", "", ""))
        return url
    except Exception:
        return url

def clean_zappyhire_url(url: str) -> str:
    """
    Zappyhire requires the 'job' query parameter.
    We strip everything else but keep '?job=...'
    """
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        
        # If 'job' param exists, reconstruct URL with ONLY that param
        if "job" in qs:
            new_query = urlencode({"job": qs["job"][0]})
            return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", new_query, ""))
            
        # If no job param, just return base (validation will likely fail later)
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    except Exception:
        return url
    
def clean_keka_url(url: str) -> str:
    """
    Keka: Replaces /applyjob/ with /jobdetails/ to ensure we point to the description.
    """
    return url.replace("/applyjob/", "/jobdetails/")

def clean_avature_url(url: str) -> str:
    """
    Avature:
    1. Normalizes locales (e.g. /fr_CA/ -> /en_US/).
    2. Preserves CRITICAL query params (folderId, pipelineId) but strips noise.
    """
    try:
        parsed = urlparse(url)
        path = parsed.path
        query = parsed.query

        # 1. Locale Fix: Replace any /xx_XX/ or /xx-XX/ at start with /en_US/
        # Matches /fr_CA/, /en-GB/, etc.
        path = re.sub(r"^/[a-z]{2}[-_][a-zA-Z]{2}/", "/en_US/", path)

        # 2. Query Param Handling
        # Job-Description and PipelineDetail require specific IDs in the query.
        # JobDetail and FolderDetail usually have IDs in the path.
        allowed_params = []
        if "folderId" in query: allowed_params.append("folderId")
        if "pipelineId" in query: allowed_params.append("pipelineId")
        # Add projectId or jobId if you encounter them in future Avature variations
        
        final_query = ""
        if allowed_params:
            qs = parse_qs(query)
            # Filter query to only keep allowed keys
            filtered_qs = {k: qs[k] for k in allowed_params if k in qs}
            final_query = urlencode(filtered_qs, doseq=True)

        return urlunparse((parsed.scheme, parsed.netloc, path, "", final_query, ""))
    except Exception:
        return url

def clean_unstop_url(url: str) -> str:
    """
    Unstop: Removes trailing '/amp' from the path if present.
    """
    try:
        parsed = urlparse(url)
        path = parsed.path
        # Remove trailing '/amp' if present
        if path.endswith('/amp'):
            path = path[:-4]
        return urlunparse((parsed.scheme, parsed.netloc, path, "", parsed.query, ""))
    except Exception:
        return url

def clean_job_title(raw_title: str) -> str:
    """
    Cleans job titles by:
    - Parsing HTML tags and extracting text,
    - Replacing HTML entities,
    - Ensuring spaces between tags and text,
    - Normalizing whitespace.
    """
    if not raw_title:
        return ""
    soup = BeautifulSoup(raw_title, "html.parser")
    # Get text with spaces between tags
    text = soup.get_text(separator=" ", strip=True)
    # Replace multiple spaces with single space
    text = re.sub(r"\s+", " ", text)
    return text

# --- CONFIGURATION ---

@dataclass
class PlatformConfig:
    name: str
    domain_keywords: List[str]
    job_path_pattern: str 
    cleaner_func: Optional[callable] = None

PLATFORM_CONFIGS = {
    "zohorecruit": PlatformConfig(
        name="zohorecruit",
        domain_keywords=["zohorecruit.in", "zohorecruit.com"],
        # Matches: /jobs/Careers/<digits>/<slug>
        job_path_pattern=r"^/jobs/[^/]+/\d+/.+$"
    ),
    
    # "zappyhire": PlatformConfig(
    #     name="zappyhire",
    #     domain_keywords=["zappyhire.com"],
    #     # Matches: /en/<company>/apply (Note: The job ID is in the query, handled by cleaner)
    #     job_path_pattern=r"^/en/[^/]+/apply$",
    #     cleaner_func=clean_zappyhire_url
    # ),
    
    "workday": PlatformConfig(
        name="workday",
        domain_keywords=["myworkdayjobs.com"],
        # Matches: (optional locale)/Company/job/Job-ID
        # We use '.*' at the start to swallow the locale '/en-US' if present
        job_path_pattern=r"^.*[a-zA-Z0-9]+/job/[^/]+$", 
        cleaner_func=clean_remove_apply
    ),
    "lever": PlatformConfig(
        name="lever",
        domain_keywords=["lever.co"],
        # Matches: /company/uuid
        job_path_pattern=r"^/[^/]+/[0-9a-fA-F-]+/?$",
        cleaner_func=clean_lever_url
    ),
    "breezy": PlatformConfig(
        name="breezy",
        domain_keywords=["breezy.hr"],
        # Matches: /p/<hex>-<slug>
        job_path_pattern=r"^/p/[0-9a-f]+-.+$",
        cleaner_func=clean_remove_apply
    ),
    
    "freshteam": PlatformConfig(
        name="freshteam",
        domain_keywords=["freshteam.com"],
        # Matches: /jobs/<id>/<slug>
        job_path_pattern=r"^/jobs/[^/]+/[^/]+/?$"
    ),

    "workable": PlatformConfig(
        name="workable",
        domain_keywords=["workable.com"],
        # Matches: /<company>/j/<shortcode>/
        # clean_remove_apply handles the /apply removal before validation
        job_path_pattern=r"^/[^/]+/j/[^/]+/?$",
        cleaner_func=clean_remove_apply
    ),

    "keka": PlatformConfig(
        name="keka",
        domain_keywords=["keka.com"],
        # Matches: /careers/jobdetails/<numeric_id>
        # clean_keka_url swaps 'applyjob' for 'jobdetails' before this runs
        job_path_pattern=r"^/careers/jobdetails/\d+/?$",
        cleaner_func=clean_keka_url
    ),

    "ashby": PlatformConfig(
        name="ashby",
        domain_keywords=["ashbyhq.com"],
        # Matches: /<company>/<uuid>
        # clean_remove_apply handles /application removal
        job_path_pattern=r"^/[^/]+/[0-9a-fA-F-]+/?$",
        cleaner_func=clean_remove_apply
    ),

    "avature": PlatformConfig(
        name="avature",
        domain_keywords=["avature.net"],
        # Loose pattern: Matches if path contains JobDetail, FolderDetail, etc.
        # This allows different variations while excluding generic /SearchJobs
        job_path_pattern=r".*?(JobDetail|FolderDetail|Job-Description|PipelineDetail).*",
        cleaner_func=clean_avature_url
    ),
    
    "icims": PlatformConfig(
        name="icims",
        domain_keywords=["icims.com"],
        # Matches: /jobs/<digits>/<slug>/job
        job_path_pattern=r"^/jobs/\d+/[^/]+/job$",
        cleaner_func=clean_icims_url
    ),

    "indeed": PlatformConfig(
        name="indeed",
        domain_keywords=["indeed.com", "indeed.in"],
        # Matches: /viewjob (Since cleaner forces this path)
        job_path_pattern=r"^/viewjob$", 
        cleaner_func=clean_indeed_url
    ),

    "unstop": PlatformConfig(
        name="unstop",
        domain_keywords=["unstop.com"],
        # Matches: /jobs/<slug>-<id> OR /internships/<slug>-<id>
        job_path_pattern=r"^/(jobs|internships)/[^/]+-\d+$",
        cleaner_func=clean_unstop_url
    ),

    "oracle": PlatformConfig(
        name="oracle",
        domain_keywords=["oraclecloud.com", "oracle.com"],
        # Matches: .../sites/<site>/job/<id>
        job_path_pattern=r"^.*/sites/[^/]+/job/\d+$",
        cleaner_func=clean_oracle_url
    ),

    "smartrecruiters": PlatformConfig(
        name="smartrecruiters",
        domain_keywords=["smartrecruiters.com"],
        # Matches: /<Company>/<digits>-<slug>
        # Excludes /oneclick-ui/ because that path won't match <digits>-<slug> usually, 
        # but to be safe, the pattern ensures the 2nd part starts with digits.
        job_path_pattern=r"^/[^/]+/\d+-[^/]+$"
    ),

    "greenhouse": PlatformConfig(
        name="greenhouse",
        domain_keywords=["greenhouse.io"],
        # Matches: /company-name/jobs/job-id
        # job-id can be numeric or alphanumeric
        job_path_pattern=r"^/[^/]+/jobs/\d+$",
        cleaner_func=None # Do not use the lever cleaner here
    ),
    
    "naukri": PlatformConfig(
        name="naukri",
        domain_keywords=["naukri.com"],
        # Matches: /job-listings-<slug>-<digits>
        # We ensure it starts with 'job-listings-' and ends with digits (Job ID)
        job_path_pattern=r"^/job-listings-.+\d+$"
    ),
    
    "others": PlatformConfig(
        name="others",
        domain_keywords=[],
        job_path_pattern=r".*"
    )
}

# --- PROCESSOR CLASS ---

class JobFeedProcessor:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    def _detect_platform_config(self, url: str) -> PlatformConfig:
        """Finds the correct config object based on the URL domain."""
        hostname = urlparse(url).hostname
        if not hostname:
            return PLATFORM_CONFIGS["others"]

        hostname = hostname.lower()
        for key, config in PLATFORM_CONFIGS.items():
            if key == "others": continue
            for keyword in config.domain_keywords:
                if keyword in hostname:
                    return config
        
        return PLATFORM_CONFIGS["others"]

    def validate_and_clean_url(self, url: str) -> Optional[str]:
        """
        1. Detects platform.
        2. Cleans the URL (runs specific cleaner OR default query strip).
        3. Validates if it matches the 'Job Post' pattern.
        """
        try:
            # 1. Detect Config (Using raw URL to ensure we don't break zappyhire yet)
            config = self._detect_platform_config(url)
            
            clean_url = url

            # 2. Cleaning Strategy
            if config.cleaner_func:
                # Use specific platform cleaner
                clean_url = config.cleaner_func(url)
            else:
                # Default: Strip query params and fragments for safety
                parsed = urlparse(url)
                clean_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))

            # 3. Validate Path Pattern
            # We parse again to check the path against regex
            parsed_clean = urlparse(clean_url)
            
            if not re.match(config.job_path_pattern, parsed_clean.path):
                # Only log debug to avoid flooding logs with noisy urls
                # logger.debug(f"Validation Failed [{config.name}]: {clean_url}")
                return None 

            return clean_url

        except Exception as e:
            logger.error(f"Url validation error for {url}: {e}")
            return None

    def _parse_published_time(self, entry_published: str) -> datetime:
        """Safely parses RSS published time."""
        try:
            return isoparse(entry_published)
        except (ValueError, TypeError):
            try:
                return datetime.strptime(entry_published, "%a, %d %b %Y %H:%M:%S %Z")
            except (ValueError, TypeError):
                return datetime.now(timezone.utc)

    async def _process_single_entry(self, entry: Dict[str, Any], feed: RssFeedSchema) -> Optional[JobSchema]:
        start_time = time.time()
        google_url = entry.get("link")
        if not google_url:
            return None

        try:
            # 1. Resolve Real URL
            real_url = google_url
            if "google.com/url" in google_url:
                try:
                    parsed_google = urlparse(google_url)
                    real_url = parse_qs(parsed_google.query)["url"][0]
                except (KeyError, IndexError):
                    async with self.session.head(google_url, allow_redirects=True, timeout=15) as head_resp:
                        real_url = str(head_resp.url)

            # 2. VALIDATE & CLEAN
            final_url = self.validate_and_clean_url(real_url)
            
            if not final_url:
                return None

            # 3. Detect Platform (Reuse config for naming)
            config = self._detect_platform_config(final_url)
            
            # Use improved title cleaner
            clean_title = clean_job_title(entry.get('title', ''))
            published_time = self._parse_published_time(entry.get('published', ''))
            job_id = hashlib.md5(final_url.encode()).hexdigest()
            job_source = feed.platform if feed.platform in ("wellfound", "linkedin") else config.name

            duration_ms = (time.time() - start_time) * 1000
            logger.info("Job entry processed", extra={
                "job_id": job_id,
                "feed_id": feed.id,
                "source": job_source,
                "category": feed.category,
                "event_category": "content_fetch",
                "pipeline_stage": "fetch",
                "duration_ms": duration_ms,
                "status": "success"
            })

            return JobSchema(
                id=job_id,
                title=clean_title,
                job_url=final_url,
                source_url=google_url,
                source=job_source,
                published_time=published_time,
                category=feed.category,
                status="pending",
                company=None,
                location=None,
                experience_required=None,
                salary_range=None,
                job_type=None,
                description_text=None,
            )

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Error processing job entry", extra={
                "url": google_url,
                "feed_id": feed.id,
                "category": feed.category,
                "event_category": "content_fetch",
                "pipeline_stage": "fetch",
                "duration_ms": duration_ms,
                "status": "failed"
            })
            return None

    async def fetch_and_process_feed(self, feed: RssFeedSchema) -> List[JobSchema]:
        """Main entry point for processing a feed."""
        start_time = time.time()
        url = feed.id

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8"
        }

        logger.info("Fetching feed", extra={
            "feed_id": feed.id,
            "feed_url": url,
            "category": feed.category,
            "event_category": "content_fetch",
            "pipeline_stage": "fetch"
        })

        try:
            async with self.session.get(url, timeout=30, headers=headers) as response:
                if response.status != 200:
                    duration_ms = (time.time() - start_time) * 1000
                    logger.warning("Feed fetch failed with non-200 status", extra={
                        "feed_id": feed.id,
                        "feed_url": url,
                        "status_code": response.status,
                        "category": feed.category,
                        "event_category": "content_fetch",
                        "pipeline_stage": "fetch",
                        "duration_ms": duration_ms
                    })
                    return []

                feed_xml = await response.text()
                parsed_feed = feedparser.parse(feed_xml)

                if not parsed_feed.entries:
                    duration_ms = (time.time() - start_time) * 1000
                    logger.info("Feed fetch completed with no entries", extra={
                        "feed_id": feed.id,
                        "feed_url": url,
                        "category": feed.category,
                        "event_category": "content_fetch",
                        "pipeline_stage": "fetch",
                        "duration_ms": duration_ms,
                        "status": "no_content"
                    })
                    return []

                tasks = [
                    self._process_single_entry(entry, feed)
                    for entry in parsed_feed.entries
                ]
                processed_jobs = await asyncio.gather(*tasks)
                
                jobs_result = [job for job in processed_jobs if job is not None]
                duration_ms = (time.time() - start_time) * 1000
                logger.info("Feed fetch and processing completed", extra={
                    "feed_id": feed.id,
                    "feed_url": url,
                    "category": feed.category,
                    "entry_count": len(parsed_feed.entries),
                    "job_count": len(jobs_result),
                    "event_category": "content_fetch",
                    "pipeline_stage": "fetch",
                    "duration_ms": duration_ms,
                    "status": "success"
                })
                return jobs_result
            
        except asyncio.TimeoutError:
            # Catch Timeout specifically to log it clearly without a massive traceback
            duration_ms = (time.time() - start_time) * 1000
            logger.warning("Feed fetch timed out", extra={
                "feed_id": feed.id,
                "duration_ms": duration_ms,
                "status": "timeout"
            })
            return []

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Critical error fetching feed", extra={
                "feed_id": feed.id,
                "feed_url": url,
                "category": feed.category,
                "event_category": "content_fetch",
                "pipeline_stage": "fetch",
                "duration_ms": duration_ms,
                "status": "failed"
            })
            return []