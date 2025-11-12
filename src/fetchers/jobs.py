import aiohttp
import asyncio
import feedparser
import hashlib
from bs4 import BeautifulSoup
from urllib.parse import urlparse, parse_qs
from typing import List, Dict, Any, Optional
from src.config import logger
from src.database.schemas import JobSchema, RssFeedSchema
from datetime import datetime, timezone
from dateutil.parser import isoparse

# --- HELPER FUNCTIONS ---

def _detect_platform(url: str) -> str:
    """Detects the job platform from the job URL."""
    hostname = urlparse(url).hostname
    if not hostname:
        return "Other"
    
    q = hostname.lower()
    if "linkedin.com" in q:
        return "LinkedIn"  # okaish title
    if "naukri.com" in q:
        return "Naukri"
    if "indeed.com" in q:
        return "Indeed"
    if "unstop.com" in q:
        return "Unstop"
    if "lever.co" in q:
        return "Lever"
    if "greenhouse.io" in q:
        return "Greenhouse" # title is bad for this
    if "wellfound.com" in q:
        return "Wellfound"
    return "Other"

def _parse_published_time(entry_published: str) -> datetime:
    """Safely parses RSS published time with fallbacks."""
    try:
        # Most reliable method for standard RSS/Atom feeds
        return isoparse(entry_published)
    except (ValueError, TypeError):
        try:
            # A common fallback format
            return datetime.strptime(entry_published, '%a, %d %b %Y %H:%M:%S %Z')
        except (ValueError, TypeError):
            # If all else fails, return the current time
            return datetime.now(timezone.utc)

async def _process_single_entry(
    session: aiohttp.ClientSession, entry: Dict[str, Any], feed: RssFeedSchema
) -> Optional[JobSchema]:
    """
    Processes a single RSS entry: resolves the real URL and formats it into a JobSchema.
    """
    google_url = entry.get('link')
    if not google_url:
        logger.warning("Skipping entry with no link.")
        return None

    try:
        # 1. Resolve the "real" URL from Google's redirect
        real_url = google_url
        if 'google.com/url' in google_url:
            try:
                parsed_google_url = urlparse(google_url)
                real_url = parse_qs(parsed_google_url.query)['url'][0]
            except (KeyError, IndexError):
                logger.warning(f"Could not parse real URL from query: {google_url}. Falling back to HEAD request.")
                # If parsing fails, resolve the redirect by making a HEAD request
                async with session.head(google_url, allow_redirects=True, timeout=15) as head_resp:
                    real_url = str(head_resp.url)
        
        # 2. Extract and clean data
        platform = _detect_platform(real_url)
        
        # If the platform is Lever and the URL ends with /apply, remove it
        if platform == "Lever" and real_url.endswith("/apply"):
            real_url = real_url[:-len("/apply")]

        clean_title = BeautifulSoup(entry.get('title', ''), 'html.parser').get_text(strip=True)
        published_time = _parse_published_time(entry.get('published', ''))
        
        # Generate a consistent ID based on the final job URL
        job_id = hashlib.md5(real_url.encode()).hexdigest()

        # 3. Construct the JobSchema object
        return JobSchema(
            id=job_id,
            title=clean_title,
            job_url=real_url,
            source_url=google_url,
            source=platform,
            published_time=published_time,
            category=feed.category,
            status="pending",
            
            # fields to be filled by ai worker later
            company=None,
            location=None,
            job_type=None,
            description_text=None
        )

    except aiohttp.ClientError as e:
        logger.error(f"Network error processing entry {google_url}: {e}")
        return None
    except Exception as e:
        logger.error(f"Failed to process RSS entry {google_url}: {e}", exc_info=True)
        return None

async def fetch_and_process_google_alert_rss(
    session: aiohttp.ClientSession, feed: RssFeedSchema
) -> List[JobSchema]:
    """
    Fetches a Google Alert RSS feed, processes all its entries,
    and returns a list of valid JobSchema objects.
    """
    url = feed.id
    logger.info(f"Fetching and processing feed: {url}")
    
    try:
        async with session.get(url, timeout=20) as response:
            # Graceful failure on bad HTTP status
            if response.status != 200:
                logger.error(f"Failed to fetch RSS feed {url}: HTTP {response.status}")
                return []
            
            feed_xml = await response.text()
            # feedparser is robust and can handle minor errors
            parsed_feed = feedparser.parse(feed_xml)
            
            if parsed_feed.bozo:
                logger.warning(f"Feed may be malformed: {url}. Exception: {parsed_feed.bozo_exception}")
            
            if not parsed_feed.entries:
                logger.info(f"No entries found in feed: {url}")
                return []
            
            # Concurrently process all entries from this one feed
            tasks = [_process_single_entry(session, entry, feed) for entry in parsed_feed.entries]
            processed_jobs = await asyncio.gather(*tasks)
            
            # Filter out any `None` results from failed processing
            valid_jobs = [job for job in processed_jobs if job is not None]
            logger.info(f"Found {len(valid_jobs)} new potential jobs from feed: {url}")
            return valid_jobs

    except aiohttp.ClientError as e:
        logger.error(f"Network error fetching feed {url}: {e}")
        return []
    except Exception as e:
        logger.error(f"A critical error occurred while fetching/parsing feed {url}: {e}", exc_info=True)
        return []