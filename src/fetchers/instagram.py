import os
import time
import shutil
import requests
import subprocess
import mimetypes
from pathlib import Path
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse

from src.config import Config, logger
from src.fetchers.base import BaseDownloader, DownloadManifest

class InstagramDownloader(BaseDownloader):
    """
    Downloads media from Instagram with a hybrid strategy:
    - Small videos (< 150MB) are downloaded directly.
    - Large videos (> 150MB) are stream-re-encoded to 720p and
      segmented into 3-minute chunks to ensure RAM safety and
      reduce downstream API calls.
    """
    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
        }
        # 150MB: A safe limit for a 1GB RAM server to process a single file.
        self.SAFE_SIZE_LIMIT_BYTES = 150 * 1024 * 1024
        logger.info(f"✅ InstagramDownloader initialized (Re-encode/Segment, Limit: {self.SAFE_SIZE_LIMIT_BYTES // (1024*1024)}MB).")

    # --- HELPER 1: Direct File Download ---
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

    # --- HELPER 2: FFMPEG Re-encode & Segment ---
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
        start_time = time.time()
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
            shutil.rmtree(download_dir)
        download_dir.mkdir(parents=True, exist_ok=True)

        image_paths: List[str] = []
        video_paths: List[str] = []
        
        try:
            logger.info("Instagram download started", extra={
                "post_id": shortcode,
                "media_count": len(media_urls),
                "event_category": "content_download",
                "pipeline_stage": "download"
            })

            for i, url in enumerate(media_urls):
                try:
                    with requests.head(url, headers=self.headers, allow_redirects=True, timeout=10) as h:
                        h.raise_for_status()
                        
                        # 1. Get Content-Type
                        media_type = h.headers.get('Content-Type', 'application/octet-stream')
                        is_image = 'image' in media_type
                        is_video = 'video' in media_type

                        # 2. Get file extension from Content-Type
                        file_ext = mimetypes.guess_extension(media_type.split(';')[0].strip())
                        if not file_ext:
                            if is_image: file_ext = '.jpg'
                            elif is_video: file_ext = '.mp4'
                            else: file_ext = '.dat' # fallback for unknown
                        
                        # 3. Get Content-Length
                        content_length = h.headers.get('Content-Length')
                        file_size = int(content_length) if content_length else 0

                    base_filename = f"{shortcode}_{i+1}"
                    filepath = download_dir / f"{base_filename}{file_ext}"


                    if is_image:
                        # --- Images: Always download directly ---
                        if self._download_direct(url, filepath):
                            image_paths.append(str(filepath))
                    
                    elif is_video:
                        # --- Videos: Use Hybrid Logic ---
                        use_recode = False
                        
                        if file_size > self.SAFE_SIZE_LIMIT_BYTES:
                            use_recode = True
                            logger.info(f"Video {url} is {file_size//(1024*1024)}MB. Using re-encode/segment.")
                        elif file_size == 0:
                            # Cannot determine size, default to safe re-encode
                            logger.warning(f"Failed to get size for {url}. Defaulting to safe re-encode.")
                            use_recode = True
                        else:
                            logger.info(f"Video {url} is {file_size//(1024*1024)}MB. Downloading directly.")

                        if use_recode:
                            # Large file: Re-encode and Segment
                            chunk_paths = self._recode_and_segment_stream(
                                url, download_dir, base_filename, file_ext
                            )
                            video_paths.extend(chunk_paths)
                        else:
                            # Small file: Download directly
                            if self._download_direct(url, filepath):
                                video_paths.append(str(filepath))
                    
                    else:
                        logger.warning(f"Skipping unknown media type '{media_type}' for URL: {url}")

                    logger.info(f"Processed media item {i + 1}/{len(media_urls)}.")

                except requests.exceptions.RequestException as head_err:
                    logger.error(f"Failed to get HEAD for media URL {url}: {head_err}. Skipping item.")
                except Exception as e:
                    logger.error(f"Failed to process media URL {url}: {e}")
                    # Continue to try and download other media

            # --- Handle the Caption ---
            caption_path: Optional[str] = None
            if caption_text:
                caption_filepath = download_dir / f"{shortcode}_caption.txt"
                caption_filepath.write_text(caption_text, encoding='utf-8')
                caption_path = str(caption_filepath)
                logger.info("Caption saved", extra={
                    "post_id": shortcode,
                    "event_category": "content_download"
                })

            if not image_paths and not video_paths:
                raise FileNotFoundError(f"No media files were successfully downloaded/segmented for {shortcode}")

            duration_ms = (time.time() - start_time) * 1000
            logger.info("Instagram download completed", extra={
                "post_id": shortcode,
                "image_count": len(image_paths),
                "video_count": len(video_paths),
                "duration_ms": duration_ms,
                "event_category": "content_download",
                "status": "success"
            })

            return DownloadManifest(
                folder_path=str(download_dir),
                content_id=shortcode,
                content_type=content_type,
                image_paths=image_paths,
                video_paths=video_paths, 
                caption_path=caption_path
            )

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Instagram download failed", extra={
                "post_id": shortcode,
                "duration_ms": duration_ms,
                "event_category": "content_download",
                "status": "failed"
            })
            self._cleanup_on_failure(str(download_dir))
            raise RuntimeError(f"Instagram download failed: {str(e)}")

    def _cleanup_on_failure(self, folder_path: str):
        logger.warning(f"Cleaning up failed download: {folder_path}")
        if os.path.exists(folder_path):
            shutil.rmtree(folder_path)