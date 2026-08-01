import sys
import os

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.database.db import Database
from src.database.schemas import RssFeedSchema
from src.config import logger

def add_feeds(feed_urls: list[str], platform: str):
    """
    Adds one or more new RSS feeds to the database.
    """
    if not feed_urls:
        print("Error: No URLs provided.")
        print("Usage: python tools/add_new_feed.py <platform> <url1> [url2] ...")
        print("Example: python tools/add_new_feed.py google_alert \"https://...\"")
        return

    db = Database()
    added_count = 0

    for url in feed_urls:
        try:
            new_feed = RssFeedSchema(id=url, platform=platform)
            db.rss_feeds.update_one(
                {"_id": new_feed.id},
                {"$set": new_feed.model_dump(by_alias=True)},
                upsert=True
            )
            
            logger.info(f"✅ Successfully added/updated feed: {url}")
            added_count += 1
        except Exception as e:
            logger.error(f"❌ Failed to add feed {url}. Error: {e}")

    logger.info(f"--- Done. Added/Updated {added_count} new feed(s). ---")

if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: python tools/add_new_feed.py <platform> <url1> [url2] ...")
        print("Example: python tools/add_new_feed.py google_alert \"https://...\"")
    else:
        platform_arg = sys.argv[1]
        feed_urls_from_args = sys.argv[2:]
        add_feeds(feed_urls_from_args, platform_arg)