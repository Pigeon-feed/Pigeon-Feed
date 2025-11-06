import os
import shutil
import requests
from pathlib import Path
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse

from src.config import Config, logger
from src.fetchers.base import BaseDownloader, DownloadManifest

class InstagramDownloader(BaseDownloader):
    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
        }
        logger.info("✅ InstagramDownloader initialized (requests-based).")

    def download(self, job: Dict[str, Any]) -> DownloadManifest:
        """
        Downloads media for an Instagram job using direct URLs from the database.
        This method does NOT interact with the Instagram API.
        """
        logger.info(f"InstagramDownloader received job: {job.get('_id')}")

        if not isinstance(job, dict):
            logger.error("Job must be a dict. Received: %s", type(job))
            raise TypeError("Job must be a dict with keys like '_id', 'media_urls', etc.")

        try:
            shortcode = job["_id"]
            content_type = job.get("post_type", "post")
            media_urls = job["media_urls"]
            caption_text = job.get("text_content", "")
        except KeyError as e:
            raise ValueError(f"Job data is missing a required field: {e}")

        if not media_urls:
            raise ValueError(f"Job for shortcode {shortcode} has no media_urls to download.")

        download_dir = Path(f"{Config.TEMP_DIR}/{content_type}_{shortcode}")
        
        if download_dir.exists():
            logger.warning(f"Found existing folder, removing: {download_dir}")
            shutil.rmtree(download_dir)
        download_dir.mkdir(parents=True, exist_ok=True)

        image_paths: List[str] = []
        video_paths: List[str] = []
        
        try:
            logger.info(f"Downloading {len(media_urls)} media items for {shortcode} to {download_dir}")

            for i, url in enumerate(media_urls):
                # Determine file extension from URL path
                parsed_path = urlparse(url).path
                file_ext = os.path.splitext(parsed_path)[1]
                if not file_ext: # Fallback for URLs without extension in path
                    file_ext = ".jpg" if "jpg" in url else ".mp4"

                # Create a simple, clean filename
                filename = f"{shortcode}_{i+1}{file_ext}"
                filepath = download_dir / filename

                # Download the file
                with requests.get(url, headers=self.headers, stream=True) as r:
                    r.raise_for_status() # Will raise an exception for 4xx/5xx errors
                    with open(filepath, 'wb') as f:
                        for chunk in r.iter_content(chunk_size=8192):
                            f.write(chunk)
                
                logger.info(f"Successfully downloaded {filepath.name}")

                # Add to the correct list for the manifest
                if file_ext.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                    image_paths.append(str(filepath))
                elif file_ext.lower() in {".mp4", ".mov"}:
                    video_paths.append(str(filepath))

            # --- Handle the Caption ---
            caption_path: Optional[str] = None
            if caption_text:
                caption_filepath = download_dir / f"{shortcode}_caption.txt"
                caption_filepath.write_text(caption_text, encoding='utf-8')
                caption_path = str(caption_filepath)
                logger.info(f"Saved caption to {caption_filepath.name}")

            if not image_paths and not video_paths:
                raise FileNotFoundError(f"No media files were successfully downloaded for {shortcode}")

            logger.info(f"📁 Download complete for {shortcode}! Manifest built.")

            return DownloadManifest(
                folder_path=str(download_dir),
                content_id=shortcode,
                content_type=content_type,
                image_paths=image_paths,
                video_paths=video_paths,
                caption_path=caption_path
            )

        except Exception as e:
            logger.error(f"Download error for {shortcode}: {e}", exc_info=True)
            self._cleanup_on_failure(str(download_dir))
            raise RuntimeError(f"Instagram download failed: {str(e)}")