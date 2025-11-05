import os
import instaloader
import time
import shutil
from pathlib import Path
from typing import Dict, Any, List, Optional
from src.config import Config, logger
from src.fetchers.base import BaseDownloader, DownloadManifest

SESSION_FILE = "temp_files/session.json"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"

class InstagramDownloader(BaseDownloader):
    def __init__(self):
        try:
            self.L = instaloader.Instaloader(
                download_videos=True,
                download_video_thumbnails=False,
                download_geotags=False,
                download_comments=False,
                save_metadata=False,
                quiet=False,
                user_agent=USER_AGENT
            )

            if not os.path.exists(SESSION_FILE):
                logger.critical(f"Session file not found at {SESSION_FILE}!")
                logger.critical("Create the session.json file first!")
                raise FileNotFoundError(f"Session file not found: {SESSION_FILE}")

            # 3. Load the session
            username_for_load = Config.INSTA_ACCOUNTS[0][0]
            
            self.L.load_session_from_file(username_for_load, SESSION_FILE)
            logger.info(f"✅ InstagramDownloader successfully loaded session for '{username_for_load}'.")
            
        except Exception as e:
            logger.critical(f"Failed to initialize authenticated Instaloader: {e}", exc_info=True)
            raise
        
        
    def download(self, job: Dict[str, Any]) -> DownloadManifest:
        """
        Downloads media for an Instagram job and returns a structured
        DownloadManifest.
        """
        logger.info(f"InstagramDownloader received job: {job.get('_id')}")

        if not isinstance(job, dict):
            logger.error("Job must be a dict. Received: %s", type(job))
            raise TypeError("Job must be a dict with keys like '_id', 'post_type', etc.")

        try:
            shortcode = job["_id"]
            content_type = job.get("post_type") or "post"
        except KeyError:
            raise ValueError("Job data is missing required field '_id'.")

        download_dir = Path(f"{Config.TEMP_DIR}/{content_type}_{shortcode}")
        
        # We always delete and re-download. 
        if download_dir.exists():
            logger.warning(f"Found existing folder, removing: {download_dir}")
            shutil.rmtree(download_dir)
        download_dir.mkdir(parents=True, exist_ok=True)

        try:
            logger.info(f"Downloading content {shortcode} to {download_dir}")
            post = instaloader.Post.from_shortcode(self.L.context, shortcode)

            # Store old patterns to restore them later
            old_dirname_pattern = self.L.dirname_pattern
            old_filename_pattern = self.L.filename_pattern

            # Set patterns for this download
            self.L.dirname_pattern = str(download_dir)
            # Use {shortcode} as basename, instaloader adds suffixes
            # e.g., Cqasdasd.jpg, Cqasdasd_1.jpg, Cqasdasd.mp4
            self.L.filename_pattern = "{shortcode}" 

            self.L.download_post(post, target=".")

            # Restore original patterns for safety
            self.L.dirname_pattern = old_dirname_pattern
            self.L.filename_pattern = old_filename_pattern

            time.sleep(1) # Small pause, as in original code

            # --- Build Manifest and Clean Up ---
            image_paths: List[str] = []
            video_paths: List[str] = []
            caption_path: Optional[str] = None
            
            # Define valid media/text extensions
            image_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
            video_exts = {".mp4", ".mov"}
            text_exts = {".txt"}

            logger.info(f"Building manifest for {download_dir}...")
            for file in download_dir.iterdir():
                suffix = file.suffix.lower()
                
                if suffix in image_exts:
                    image_paths.append(str(file))
                elif suffix in video_exts:
                    video_paths.append(str(file))
                elif suffix in text_exts:
                    # Instaloader saves {shortcode}.txt
                    caption_path = str(file)
                else:
                    # This is a file we don't want, e.g., .json.xz
                    logger.info(f"Cleaning up non-media file: {file.name}")
                    file.unlink() 

            if not image_paths and not video_paths:
                raise FileNotFoundError(f"No media files were found in {download_dir}")

            logger.info(f"📁 Download complete! Manifest built.")
            
            # --- Return the Manifest Contract ---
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
            # Use the method from BaseDownloader
            self._cleanup_on_failure(str(download_dir))
            # Re-raise the exception to fail the job in the worker
            raise RuntimeError(f"Instagram download failed: {str(e)}")