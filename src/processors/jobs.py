import aiohttp
import hashlib
from bs4 import BeautifulSoup
from urllib.parse import urlparse, parse_qs
from typing import Dict, Any, Optional
from src.config import logger
from src.database.schemas import JobSchema, RssFeedSchema # Import RssFeedSchema
from datetime import datetime, timezone
from dateutil.parser import isoparse

# --- Trust Scoring Configuration ---
# You can move these to a config file for easier tuning

# 1. Domain Trust: Score bonus for known, trusted domains
TRUSTED_DOMAINS = {
    "linkedin.com": 0.25,
    "lever.co": 0.2,       # Common ATS
    "greenhouse.io": 0.2,  # Common ATS
    "naukri.com": 0.15,
    "indeed.com": 0.15,
    "glassdoor.com": 0.1,
    "unstop.com": 0.1,
    "zohorecruit.com": 0.15
}

# 2. Content Quality: Keywords that indicate a professional software job
TECH_KEYWORDS = [
    'python', 'java', 'c#', 'javascript', 'typescript', 'react', 'angular', 'vue',
    'node.js', 'django', 'flask', 'spring', 'aws', 'azure', 'gcp', 'cloud', 'docker',
    'kubernetes', 'sql', 'nosql', 'mongodb', 'postgresql', 'api', 'rest', 'graphql',
    'microservices', 'git', 'cicd', 'jenkins', 'agile', 'scrum', 'testing', 'qa',
    'machine learning', 'data science', 'ai', 'tensorflow', 'pytorch', 'backend',
    'frontend', 'full stack', 'devops', 'sre'
]
PROFESSIONAL_KEYWORDS = [
    'responsibilities', 'qualifications', 'requirements', 'experience', 'degree',
    'skills', 'benefits', 'salary', 'team', 'culture', 'mission'
]
SPAM_KEYWORDS = [
    'urgent hiring', 'immediate joining', 'no experience required', 'get paid', 'work from home opportunity'
]


def _calculate_trust_score(description_text: str, source: str) -> float:
    """
    Calculates a trust score based on the source domain and job description content.
    A higher score indicates a more trustworthy and higher-quality job post.
    """
    if not description_text or len(description_text) < 200:
        return 0.1  # Very short descriptions are untrustworthy

    text_lower = description_text.lower()
    score = 0.4  # Start with a neutral base score

    # 1. Boost score for trusted domains
    for domain, bonus in TRUSTED_DOMAINS.items():
        if domain in source:
            score += bonus
            break # Apply only the first matched bonus

    # 2. Analyze content for quality signals
    tech_count = sum(1 for keyword in TECH_KEYWORDS if keyword in text_lower)
    prof_count = sum(1 for keyword in PROFESSIONAL_KEYWORDS if keyword in text_lower)
    spam_count = sum(1 for keyword in SPAM_KEYWORDS if keyword in text_lower)

    # Add bonus for mentioning multiple technologies (a good signal for software jobs)
    if tech_count > 3:
        score += 0.2
    elif tech_count > 1:
        score += 0.1

    # Add bonus for professional structure
    if prof_count > 3:
        score += 0.15
    elif prof_count > 1:
        score += 0.05

    # Penalize for spammy language
    if spam_count > 0:
        score -= 0.3 * spam_count

    # 3. Penalize for being too short or too long (often happens with scraped junk)
    if len(description_text) < 400:
        score -= 0.1

    # Clamp the score between 0.0 and 1.0
    return max(0.0, min(1.0, score))


# --- Helper functions (mostly unchanged) ---

def _clean_text(html_content: str) -> str:
    """Cleans HTML content into readable text."""
    try:
        soup = BeautifulSoup(html_content, 'html.parser')
        main_content = soup.find('main') or \
                       soup.find('div', {'role': 'main'}) or \
                       soup.find('div', class_=lambda x: x and 'job-description' in x) or \
                       soup.find('article') or \
                       soup.find('body')
        if main_content:
            return main_content.get_text(separator=' ', strip=True)
        return ""
    except Exception:
        return ""

def _guess_company(title: str, source: str) -> str:
    """Simple helper to guess company from title."""
    parts = title.split(' - ')
    if len(parts) > 1:
        return parts[1].strip()
    parts = title.split(' at ')
    if len(parts) > 1:
        return parts[1].strip()
    return source

def _parse_published_time(entry_published: str) -> datetime:
    """Safely parses RSS published time."""
    try:
        return isoparse(entry_published)
    except Exception:
        try:
            return datetime.strptime(entry_published, '%a, %d %b %Y %H:%M:%S %Z')
        except Exception:
            return datetime.now(timezone.utc)


async def process_rss_entry(
    session: aiohttp.ClientSession, entry: Dict[str, Any], feed: RssFeedSchema
) -> Optional[JobSchema]:
    """
    Takes a single RSS entry, follows the link, parses the page,
    and creates a JobSchema with a calculated trust score.
    """
    try:
        google_url = entry.get('link', '')
        if not google_url:
            return None

        # 1. Get the "real" URL (logic is unchanged and robust)
        real_url = google_url
        if 'google.com/url' in google_url:
            try:
                parsed_url = urlparse(google_url)
                real_url = parse_qs(parsed_url.query)['url'][0]
            except Exception:
                logger.warning(f"Could not parse real URL from: {google_url}. Using redirect.")
                async with session.head(google_url, allow_redirects=True) as head_resp:
                    real_url = str(head_resp.url)
        
        source = urlparse(real_url).hostname.replace('www.', '')

        # 2. Visit the page
        async with session.get(real_url) as response:
            if response.status != 200:
                logger.warning(f"Job page returned {response.status}: {real_url}")
                return None
            html_content = await response.text()

        # 3. Parse, Clean, and Score
        description_text = _clean_text(html_content)
        # --- UPDATED: Use the new trust score function ---
        trust_score = _calculate_trust_score(description_text, source)

        # 4. Filter out only the absolute lowest quality results
        if trust_score < 0.3:
            logger.info(f"Skipping low-trust job (Score: {trust_score:.2f}): {real_url}")
            return None

        # 5. Format into JobSchema
        clean_title = BeautifulSoup(entry.get('title', ''), 'html.parser').get_text()
        company = _guess_company(clean_title, source)
        published_time = _parse_published_time(entry.get('published', ''))
        job_id = hashlib.md5(real_url.encode()).hexdigest()

        return JobSchema(
            id=job_id,
            title=clean_title,
            company=company,
            job_url=real_url,
            source_url=google_url,
            source=source,
            category=feed.category, 
            published_time=published_time,
            description_text=description_text,
            trust_score=trust_score,
        )

    except aiohttp.ClientError as e:
        logger.error(f"Network error processing job {entry.get('link')}: {e}")
        return None
    except Exception as e:
        logger.error(f"Failed to parse job page {entry.get('link')}: {e}", exc_info=True)
        return None