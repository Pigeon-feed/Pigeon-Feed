import os
import requests
import shutil
from pathlib import Path
from typing import Dict, Any, List
from urllib.parse import urlparse

from src.config import Config, logger
from src.fetchers.base import BaseDownloader, DownloadManifest


class TwitterDownloader(BaseDownloader):
    """
    Downloads media (videos/images) and text from a Twitter job document.
    Returns a DownloadManifest for the pipeline.
    """

    def __init__(self):
        self.temp_dir = Path(Config.TEMP_DIR)
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
        }
        logger.info("TwitterDownloader initialized.")

    def _get_file_extension(self, url: str) -> str:
        """Extracts the file extension (e.g., .mp4, .jpg) from a URL."""
        try:
            path = urlparse(url).path
            # Get extension from the path component
            extension = os.path.splitext(path)[1]
            if not extension or "?" in extension:
                # Handle cases like .mp4?tag=21
                return Path(url.split("?")[0]).suffix
            return extension.lower()
        except Exception as e:
            logger.warning(f"Could not determine extension for {url}: {e}")
            return ".unknown"

    def _get_content_type(self, media_urls: List[str]) -> str:
        """
        Determines the content type based on the media URLs.
        Matches the logic expected by the pipeline.
        """
        if not media_urls:
            return "text"  # Text-only tweet

        has_video = any(".mp4" in url for url in media_urls)
        has_image = any(
            any(ext in url for ext in [".jpg", ".jpeg", ".png"]) for url in media_urls
        )

        if has_video and len(media_urls) == 1:
            return "video"
        if not has_video and has_image and len(media_urls) == 1:
            return "post"
        if len(media_urls) > 1:
            return "album"
        if has_video:
            return "video"

        return "post"  # Default fallback

    def download(self, job: Dict[str, Any]) -> DownloadManifest:
        """
        Downloads all media and text for a given Twitter job and
        returns a DownloadManifest.
        """
        tweet_id = job["_id"]
        folder_path = self.temp_dir / f"twitter_{tweet_id}"
        
        # --- Start Clean ---
        if folder_path.exists():
            logger.warning(f"Found existing folder, removing: {folder_path}")
            shutil.rmtree(folder_path)
        
        try:
            os.makedirs(folder_path, exist_ok=True)

            media_urls = job.get("media_urls", [])
            
            # --- Initialize manifest lists ---
            image_paths: List[str] = []
            video_paths: List[str] = []
            
            image_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
            video_exts = {".mp4", ".mov"}

            # --- 1. Download Media ---
            for i, url in enumerate(media_urls):
                try:
                    ext = self._get_file_extension(url)
                    if ext == ".unknown":
                        logger.warning(f"Skipping media with unknown extension: {url}")
                        continue
                        
                    # Use a clear, indexed filename
                    filename = f"media_{i:02d}{ext}"
                    filepath = folder_path / filename

                    logger.info(f"Downloading {url} to {filepath}...")
                    with requests.get(
                        url, headers=self.headers, stream=True, timeout=60
                    ) as r:
                        r.raise_for_status()
                        with open(filepath, "wb") as f:
                            for chunk in r.iter_content(chunk_size=8192):
                                f.write(chunk)
                    
                    # --- Add to manifest lists ---
                    if ext in image_exts:
                        image_paths.append(str(filepath))
                    elif ext in video_exts:
                        video_paths.append(str(filepath))

                    logger.info(f"Downloaded media item {i + 1}/{len(media_urls)}.")

                except Exception as e:
                    logger.error(f"Failed to download media URL {url}: {e}")
                    # Continue to try and download other media

            # --- 2. Save Text Content ---
            text_content = job.get("text_content", "")
            # Use the {tweet_id}.txt convention, same as instaloader
            text_filename = f"{tweet_id}.txt"
            text_path = folder_path / text_filename

            text_path.write_text(text_content, encoding="utf-8")
            caption_path = str(text_path) # Add to manifest
            logger.info(f"Saved text content to {text_path}")

            # --- 3. Determine Content Type ---
            content_type = self._get_content_type(media_urls)

            # --- 4. Return the Manifest Contract ---
            return DownloadManifest(
                folder_path=str(folder_path),
                content_id=tweet_id,
                content_type=content_type,
                image_paths=image_paths,
                video_paths=video_paths,
                caption_path=caption_path
            )

        except Exception as e:
            logger.error(
                f"TwitterDownloader failed for job {tweet_id}: {e}", exc_info=True
            )
            # Use the method from BaseDownloader
            self._cleanup_on_failure(str(folder_path))
            raise # Re-raise the exception to fail the job

if __name__ == "__main__":
    # Simple test case
    downloader = TwitterDownloader()
    test_job = {
        "_id": "1983661036533379486",
        "media_urls": [
            "https://video.twimg.com/amplify_video/1983660987342544896/vid/avc1/896x512/1bOrUdxAdoxiluzy.mp4?tag=21",
        ],
        "text_content": "This is a sample tweet text.",
    }
    result = downloader.download(test_job)
    print(result)