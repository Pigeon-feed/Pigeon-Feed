from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field
import os
import shutil
from src.config import logger

@dataclass
class DownloadManifest:
    """
    A structured "manifest" of all files downloaded by a downloader.
    This is the standard contract between any downloader and the pipeline.
    
    It tells the pipeline *exactly* what was downloaded and where,
    so the pipeline doesn't have to guess filenames or extensions.
    """
    # --- Core Info ---
    folder_path: str
    content_id: str
    content_type: str  # e.g., 'post', 'video', 'album', 'text'

    # --- File Manifest ---
    # A list of absolute paths to all downloaded images
    image_paths: List[str] = field(default_factory=list)
    
    # A list of absolute paths to all downloaded videos
    video_paths: List[str] = field(default_factory=list)
    
    # The absolute path to the downloaded .txt caption file
    caption_path: Optional[str] = None
    
    # --- Status (for worker/pipeline) ---
    # This field is not currently used by the downloader but
    # standardizes the "skip" concept if you re-introduce it
    # at the worker level.
    status: str = "success"


class BaseDownloader(ABC):
    
    @abstractmethod
    def download(self, job: Dict[str, Any]) -> DownloadManifest:
        """
        Downloads content for a job and returns a manifest of downloaded files.
        
        Args:
            job: The job dictionary from the database.

        Returns:
            A DownloadManifest object.
        
        Raises:
            Any exception on failure. The caller is responsible for handling.
        """
        pass

    def _cleanup_on_failure(self, folder_path: str):
        """
        Utility function to remove a download directory if an error occurs.
        """
        if folder_path and os.path.exists(folder_path):
            try:
                shutil.rmtree(folder_path)
                logger.warning(f"Cleaned up failed download folder: {folder_path}")
            except Exception as e:
                logger.error(f"Failed to cleanup directory {folder_path}: {e}")