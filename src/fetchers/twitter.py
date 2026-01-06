import os
import time
import requests
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse

from src.config import Config, logger
from src.fetchers.base import BaseDownloader, DownloadManifest


class TwitterDownloader(BaseDownloader):
    """
    Downloads media from Twitter with a hybrid strategy:
    - Small videos (< 150MB) are downloaded directly.
    - Large videos (> 150MB) are stream-re-encoded to 720p and
      segmented into 3-minute chunks to ensure RAM safety and
      reduce downstream API calls.
    """

    def __init__(self):
        self.temp_dir = Path(Config.TEMP_DIR)
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
        }
        # 150MB: A safe limit for a 1GB RAM server to process a single file.
        self.SAFE_SIZE_LIMIT_BYTES = 150 * 1024 * 1024
        logger.info(f"TwitterDownloader initialized (Re-encode/Segment, Limit: {self.SAFE_SIZE_LIMIT_BYTES // (1024*1024)}MB).")

    # --- Original helper methods (no change) ---
    def _get_file_extension(self, url: str) -> str:
        try:
            path = urlparse(url).path
            extension = os.path.splitext(path)[1]
            if not extension or "?" in extension:
                return Path(url.split("?")[0]).suffix
            return extension.lower()
        except Exception as e:
            logger.warning(f"Could not determine extension for {url}: {e}")
            return ".unknown"

    def _get_content_type(self, media_urls: List[str]) -> str:
        # ... (no change to this method) ...
        if not media_urls:
            return "text"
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
        return "post"

    # --- HELPER 1: Direct File Download (Unchanged) ---
    def _download_direct(self, url: str, filepath: Path) -> bool:
        """Downloads a single file directly to the given path."""
        try:
            with requests.get(
                url, headers=self.headers, stream=True, timeout=60
            ) as r:
                r.raise_for_status()
                with open(filepath, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        f.write(chunk)
            logger.info(f"Downloaded file {filepath.name}")
            return True
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to download {url}: {e}")
            return False

    # --- UPDATED HELPER 2: FFMPEG Re-encode & Segment ---
    def _recode_and_segment_stream(
        self, url: str, download_dir: Path, base_filename: str, ext: str
    ) -> List[str]:
        """
        Downloads a large video by streaming it into ffmpeg,
        re-encoding to 720p, and segmenting into 3-minute chunks.
        """
        logger.warning(f"Large video detected. Re-encoding/segmenting {base_filename}{ext} to 720p...")
        
        segment_pattern = f"{base_filename}_720p_chunk_%03d{ext}"
        segment_filepath_pattern = download_dir / segment_pattern

        # This command re-encodes to 720p, 2Mbps video, 128kbps audio
        # It segments into 180-second (3-minute) chunks
        ffmpeg_cmd = [
            'ffmpeg',
            '-i', 'pipe:0',          # Read from stdin
            
            # Video settings: 720p, fast preset, 2Mbps
            '-vf', 'scale=-2:720',   # Scale to 720p height, maintain aspect
            '-c:v', 'libx264',       # Use x264 encoder
            '-preset', 'fast',       # 'fast' or 'veryfast' is crucial for 1vCPU
            '-b:v', '2000k',         # 2 Mbps bitrate (good for 720p)
            
            # Audio settings: 128kbps AAC
            '-c:a', 'aac',
            '-b:a', '128k',
            
            # Segmentation settings
            '-f', 'segment',
            '-segment_time', '180',  # 3-minute chunks
            '-reset_timestamps', '1',
            '-map', '0',             # Include all streams
            
            str(segment_filepath_pattern)
        ]

        process = None
        created_chunks: List[str] = []
        try:
            with requests.get(url, headers=self.headers, stream=True) as r:
                r.raise_for_status()
                
                process = subprocess.Popen(
                    ffmpeg_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=str(download_dir)
                )
                
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        try:
                            process.stdin.write(chunk)
                        except (IOError, BrokenPipeError):
                            logger.warning(f"ffmpeg pipe broke for {url}. Stopping stream.")
                            break
                
                process.stdin.close()
                stdout_data, stderr_data = process.communicate(timeout=1800) # 30 min timeout for long encodes

                if process.returncode != 0:
                    logger.error(
                        f"ffmpeg re-encode failed for {url}. Code: {process.returncode}\n"
                        f"Stderr: {stderr_data.decode('utf-8', errors='ignore')}"
                    )
                    return []

                # Find all created chunks
                for segment_file in download_dir.glob(f"{base_filename}_720p_chunk_*{ext}"):
                    created_chunks.append(str(segment_file))
                
                logger.info(f"Successfully re-encoded into {len(created_chunks)} 720p chunks.")
                return created_chunks

        except Exception as e:
            logger.error(f"Video re-code/segment failed for {url}: {e}", exc_info=True)
            if process and process.poll() is None:
                process.kill()
            return []

    # --- Main Download Method (Updated) ---
    def download(self, job: Dict[str, Any]) -> DownloadManifest:
        """
        Downloads all media and text for a given Twitter job using
        a hybrid (direct/re-encode) strategy.
        """
        start_time = time.time()
        tweet_id = job["_id"]
        folder_path = self.temp_dir / f"twitter_{tweet_id}"
        
        if folder_path.exists():
            shutil.rmtree(folder_path)
        
        try:
            os.makedirs(folder_path, exist_ok=True)
            logger.info("Twitter download started", extra={
                "post_id": tweet_id,
                "event_category": "content_download",
                "pipeline_stage": "download",
                "service": "TwitterDownloader"
            })

            media_urls = job.get("media_urls", [])
            image_paths: List[str] = []
            video_paths: List[str] = []
            
            image_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
            video_exts = {".mp4", ".mov"}

            # --- 1. Download Media (with HYBRID logic) ---
            for i, url in enumerate(media_urls):
                try:
                    ext = self._get_file_extension(url)
                    if ext == ".unknown":
                        logger.warning("Skipping media with unknown extension", extra={
                            "post_id": tweet_id,
                            "url": url,
                            "event_category": "content_download",
                            "pipeline_stage": "download"
                        })
                        continue
                        
                    base_filename = f"media_{i:02d}"
                    filepath = folder_path / f"{base_filename}{ext}"

                    if ext in image_exts:
                        # --- Images: Always download directly ---
                        if self._download_direct(url, filepath):
                            image_paths.append(str(filepath))
                    
                    elif ext in video_exts:
                        # --- Videos: Use Hybrid Logic ---
                        use_recode = False
                        try:
                            # Check the size first
                            with requests.head(url, headers=self.headers, allow_redirects=True, timeout=5) as h:
                                h.raise_for_status()
                                content_length = h.headers.get('Content-Length')
                                
                                if content_length and int(content_length) > self.SAFE_SIZE_LIMIT_BYTES:
                                    use_recode = True
                                    size_mb = int(content_length) // (1024 * 1024)
                                    logger.info("Video size exceeds safe limit, using re-encode", extra={
                                        "post_id": tweet_id,
                                        "url": url,
                                        "size_mb": size_mb,
                                        "event_category": "content_download",
                                        "pipeline_stage": "download"
                                    })
                                else:
                                    logger.info("Video is small, downloading directly", extra={
                                        "post_id": tweet_id,
                                        "url": url,
                                        "event_category": "content_download",
                                        "pipeline_stage": "download"
                                    })
                        
                        except requests.exceptions.RequestException as head_err:
                            logger.warning("Failed to get HEAD for video URL, defaulting to re-encode", extra={
                                "post_id": tweet_id,
                                "url": url,
                                "error": str(head_err),
                                "event_category": "content_download",
                                "pipeline_stage": "download"
                            })
                            use_recode = True

                        if use_recode:
                            # Large file: Re-encode and Segment
                            chunk_paths = self._recode_and_segment_stream(
                                url, folder_path, base_filename, ext
                            )
                            video_paths.extend(chunk_paths)
                        else:
                            # Small file: Download directly
                            if self._download_direct(url, filepath):
                                video_paths.append(str(filepath))
                    
                    logger.info("Media item processed", extra={
                        "post_id": tweet_id,
                        "item_index": i + 1,
                        "total_items": len(media_urls),
                        "event_category": "content_download",
                        "pipeline_stage": "download"
                    })

                except Exception as e:
                    logger.error("Failed to process media URL", extra={
                        "post_id": tweet_id,
                        "url": url,
                        "error": str(e),
                        "event_category": "content_download",
                        "pipeline_stage": "download"
                    })
                    # Continue to try and download other media

            # --- 2. Save Text Content ---
            text_content = job.get("text_content", "")
            text_filename = f"{tweet_id}.txt"
            text_path = folder_path / text_filename
            text_path.write_text(text_content, encoding="utf-8")
            caption_path = str(text_path)
            logger.info("Caption saved", extra={
                "post_id": tweet_id,
                "path": caption_path,
                "event_category": "content_download",
                "pipeline_stage": "download"
            })

            # --- 3. Determine Content Type ---
            content_type = self._get_content_type(media_urls)

            # --- 4. Return the Manifest Contract ---
            image_count = len(image_paths)
            video_count = len(video_paths)
            duration_ms = (time.time() - start_time) * 1000
            logger.info("Twitter download completed", extra={
                "post_id": tweet_id,
                "image_count": image_count,
                "video_count": video_count,
                "event_category": "content_download",
                "pipeline_stage": "download",
                "duration_ms": duration_ms,
                "status": "success"
            })
            return DownloadManifest(
                folder_path=str(folder_path),
                content_id=tweet_id,
                content_type=content_type,
                image_paths=image_paths,
                video_paths=video_paths, 
                caption_path=caption_path
            )

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Twitter download failed", extra={
                "post_id": tweet_id,
                "event_category": "content_download",
                "pipeline_stage": "download",
                "duration_ms": duration_ms,
                "status": "failed"
            })
            self._cleanup_on_failure(str(folder_path))
            raise

    # Make sure this cleanup method is defined, e.g., in BaseDownloader
    def _cleanup_on_failure(self, folder_path: str):
        logger.warning("Cleaning up failed download", extra={
            "path": folder_path,
            "event_category": "cleanup"
        })
        if os.path.exists(folder_path):
            shutil.rmtree(folder_path)
            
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