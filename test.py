import os
import asyncio
import aiohttp
import shutil
from typing import Dict, Any, Optional

from twscrape import API, Tweet

# --- Mock Logger and Config for Standalone Testing ---
class MockLogger:
    def info(self, msg): print(f"INFO: {msg}")
    def warning(self, msg): print(f"WARNING: {msg}")
    def error(self, msg, **kwargs): print(f"ERROR: {msg}")
    def debug(self, msg): print(f"DEBUG: {msg}")
    def critical(self, msg): print(f"CRITICAL: {msg}")

class MockConfig:
    TEMP_DIR = "temp_files"
    TWITTER_ACCOUNTS = [
        ("Jayendravoutla", "fakepassword", "fakeemail@email.com", "fakemailpassword"),
    ]

class MockContentItemSchema:
    def __init__(self, id, source_url, platform, channel_username, **kwargs):
        self.id = id
        self.source_url = source_url
        self.platform = platform
        self.channel_username = channel_username

logger = MockLogger()
Config = MockConfig()
ContentItemSchema = MockContentItemSchema
# --- End Mocks ---

SESSION_FILE = os.path.join(Config.TEMP_DIR, "accounts.db")
api = API(SESSION_FILE)


async def initialize_twitter_api():
    logger.info(f"Attempting to load session from '{SESSION_FILE}'...")
    accounts = await api.pool.get_all()
    active_accounts = [acc for acc in accounts if acc.active]

    if active_accounts:
        logger.info(f"✅ Session loaded successfully. Found {len(active_accounts)} active account(s).")
    else:
        logger.warning("No active accounts found in session file. Attempting to add from config and re-login.")


class TwitterDownloader:
    async def _download_media_file(self, session, url, path):
        """Download a single media file with safety checks."""
        try:
            async with session.get(url) as resp:
                if resp.status == 200:
                    with open(path, "wb") as f:
                        f.write(await resp.read())
                    return True
                else:
                    logger.warning(f"Failed to fetch {url}, HTTP {resp.status}")
        except Exception as e:
            logger.error(f"Error while downloading {url}: {e}")
        return False

    async def download(self, job: ContentItemSchema) -> Optional[Dict[str, Any]]:
        accounts = await api.pool.get_all()
        if not any(acc.active for acc in accounts):
            logger.error("Cannot download tweet. No active Twitter accounts available.")
            return None

        tweet_id = int(job.id)
        folder_path = os.path.join(Config.TEMP_DIR, f"twitter_{tweet_id}")
        if os.path.exists(folder_path):
            shutil.rmtree(folder_path)
        os.makedirs(folder_path, exist_ok=True)

        try:
            logger.info(f"Fetching details for tweet ID: {tweet_id}")
            tweet: Optional[Tweet] = await api.tweet_details(tweet_id)
            if not tweet:
                raise FileNotFoundError(f"Tweet {tweet_id} not found or not accessible.")

            # Save tweet text
            text_content = tweet.rawContent or ""
            with open(os.path.join(folder_path, "tweet.txt"), "w", encoding="utf-8") as f:
                f.write(text_content.strip())

            media_urls = []

            # --- Extract media robustly ---
            if tweet.media:
                # Photos
                if getattr(tweet.media, "photos", None):
                    for photo in tweet.media.photos:
                        if hasattr(photo, "url") and photo.url:
                            media_urls.append(photo.url)

                # Videos / GIFs
                if getattr(tweet.media, "videos", None):
                    for video in tweet.media.videos:
                        if hasattr(video, "variants") and video.variants:
                            try:
                                # Convert all variants to a uniform structure
                                variants = []
                                for v in video.variants:
                                    if isinstance(v, dict):
                                        variants.append(v)
                                    else:
                                        # Newer twscrape objects
                                        variants.append({
                                            "url": getattr(v, "url", None),
                                            "bitrate": getattr(v, "bitrate", 0),
                                            "content_type": getattr(v, "content_type", None)
                                        })

                                # Pick highest bitrate available
                                best_variant = max(
                                    (v for v in variants if v.get("url")),
                                    key=lambda v: v.get("bitrate", 0),
                                    default=None
                                )
                                if best_variant and best_variant["url"]:
                                    media_urls.append(best_variant["url"])
                            except Exception as ve:
                                logger.warning(f"⚠️ Could not parse video variants for tweet {tweet_id}: {ve}")
                        elif hasattr(video, "url") and video.url:
                            media_urls.append(video.url)

            # --- Download Media ---
            if media_urls:
                logger.info(f"Found {len(media_urls)} media file(s). Starting download...")
                async with aiohttp.ClientSession() as session:
                    tasks = []
                    for i, url in enumerate(media_urls):
                        ext = url.split("?")[0].split(".")[-1]
                        if len(ext) > 5:  # fallback if weird URL
                            ext = "mp4"
                        media_path = os.path.join(folder_path, f"media_{i}.{ext}")
                        tasks.append(self._download_media_file(session, url, media_path))
                    await asyncio.gather(*tasks)
            else:
                logger.info("No media found in tweet.")

            logger.info(f"✅ Successfully processed tweet {tweet_id}")
            return {"folder_path": folder_path, "content_type": "tweet"}

        except Exception as e:
            logger.error(f"Failed to download content for tweet {job.id}: {e}")
            shutil.rmtree(folder_path, ignore_errors=True)
            return None


async def main():
    await initialize_twitter_api()
    accounts = await api.pool.get_all()
    if not any(acc.active for acc in accounts):
        logger.error("Aborting test run due to login failure.")
        return

    downloader = TwitterDownloader()
    test_job = MockContentItemSchema(
        id="1983853791859642617", source_url="", platform="twitter", channel_username=""
    )
    result = await downloader.download(job=test_job)
    if result:
        logger.info(f"✅ Download successful. Content saved in: {result['folder_path']}")
    else:
        logger.error("❌ Download failed.")


if __name__ == "__main__":
    asyncio.run(main())
