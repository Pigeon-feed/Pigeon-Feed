import asyncio
from typing import Optional

import aiohttp
from src.logging_config import get_category_logger

# Use a category logger for jina logs
logger = get_category_logger("jina")


class Fetcher:
    """Handles fetching of web content."""

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    async def get_jina_content(self, url: str) -> Optional[str]:
        """
        Fetches clean, reader-friendly markdown from Jina AI.

        Args:
            url: Job posting URL

        Returns:
            Markdown content or None if failed
        """
        jina_reader_url = f"https://r.jina.ai/{url}"

        logger.info(f"Fetching content from Jina for: {url}")
        try:
            async with self.session.get(jina_reader_url, timeout=60) as response:
                if response.status == 200:
                    content = await response.text()
                    return content
                else:
                    logger.error(
                        f"Jina request failed with status {response.status} for {url}"
                    )
                    return None
        except asyncio.TimeoutError:
            logger.error(f"Jina request timed out for {url}")
            return None
        except Exception as e:
            logger.error(f"Error fetching from Jina: {e}", exc_info=True)
            return None