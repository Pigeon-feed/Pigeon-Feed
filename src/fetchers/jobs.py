import feedparser
import aiohttp
from typing import List, Dict, Any
from src.config import logger

async def fetch_google_alert_rss(
    session: aiohttp.ClientSession, url: str
) -> List[Dict[str, Any]]:
    """Fetches and parses a Google Alert RSS feed."""
    logger.info(f"Fetching RSS feed: {url}")
    try:
        # Use feedparser, but fetch the data with our async session
        async with session.get(url) as response:
            if response.status != 200:
                logger.error(f"Failed to fetch RSS feed {url}: HTTP {response.status}")
                return []
            
            feed_xml = await response.text()
            parsed_feed = feedparser.parse(feed_xml)
            
            if parsed_feed.bozo:
                logger.error(f"Feed is malformed: {url}. Error: {parsed_feed.bozo_exception}")
                return []
            
            return parsed_feed.entries

    except Exception as e:
        logger.error(f"Failed to fetch/parse RSS feed {url}: {e}", exc_info=True)
        return []
