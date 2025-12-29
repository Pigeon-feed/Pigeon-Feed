import time
import os
import shutil
from typing import Optional
from src.database.db import Database
from src.services.pipeline import ProcessingServices, PipelineOrchestrator
from src.extractors.report_parser import parse_report
from src.config import Config
from src.logging_config import get_category_logger
from src.processors.image import ImageProcessor
from src.processors.video import VideoProcessor
from src.fetchers.instagram import InstagramDownloader
from src.fetchers.twitter import TwitterDownloader
from src.processors.audio import AudioProcessor
from src.processors.evaluator import Evaluator
from src.summarizers.final_summarizer import FinalSummarizer
from src.database.vector_store import VectorStore, VectorStoreError

# Use a category logger for worker logs
logger = get_category_logger("worker")


class WorkerService:
    """
    Content processing worker for social media posts (Instagram, Twitter).
    """

    def __init__(self):
        """Initialize worker with all required services."""
        self.db = Database()
        self.worker_id = f"worker_{os.getpid()}"
        self.insta_downloader = InstagramDownloader()
        self.twitter_downloader = TwitterDownloader()
        
        # Initialize processing pipeline
        services = ProcessingServices(
            video=VideoProcessor(),
            image=ImageProcessor(),
            audio=AudioProcessor(),
            evaluator=Evaluator(),
            summarizer=FinalSummarizer(),
        )
        self.pipeline = PipelineOrchestrator(services)
        
        # Initialize vector store with startup health check
        try:
            self.vector_store = VectorStore()
            if not self.vector_store.health_check():
                logger.warning(
                    f"[{self.worker_id}] VectorStore health check failed on startup"
                )
        except Exception as e:
            logger.error(
                f"[{self.worker_id}] Failed to initialize VectorStore: {e}",
                exc_info=True
            )
            self.vector_store = None
        
        logger.info(f"✅ Worker {self.worker_id} initialized.")

    def _store_to_vector_db(
        self, 
        post_id: str, 
        text: str, 
        metadata: dict
    ) -> bool:
        """
        Store processed content to vector database for semantic search.
        """
        if not self.vector_store:
            logger.error(
                f"[{self.worker_id}] VectorStore not initialized. "
                "Cannot store embedding."
            )
            return False
        
        try:
            logger.debug(f"[{self.worker_id}] Storing embedding for {post_id}...")
            
            # This is a blocking, CPU-bound operation - safe in thread pool
            success = self.vector_store.store_processed_data(
                post_id=post_id,
                text=text,
                metadata=metadata
            )
            return success
            
        except VectorStoreError as e:
            # Vector store operation failed (network, rate-limit, validation)
            logger.error(
                f"[{self.worker_id}] Vector storage failed for {post_id}: {e}",
                exc_info=False  # Already logged in VectorStore
            )
            # DON'T fail the entire job - MongoDB is source of truth
            return False
            
        except Exception as e:
            # Unexpected error
            logger.error(
                f"[{self.worker_id}] Unexpected error storing vector for {post_id}: {e}",
                exc_info=True
            )
            return False

    def run_once(self) -> None:
        """
        Claims and processes a single pending item from the database queue.
        This is the main worker loop called by the scheduler every 20 minutes.
        """
        # Step 0: Try to claim a job
        job = self.db.claim_pending_item()
        if not job:
            logger.info(f"[{self.worker_id}] No pending jobs found. Resting.")
            return

        logger.debug(f"[{self.worker_id}] Job type: {type(job)}")
        
        post_id: Optional[str] = None
        try:
            # Extract job details
            post_id = job["_id"]
            url = job["source_url"]
            platform = job.get("platform")
            media_urls = job.get("media_urls", [])
            
        except KeyError as e:
            logger.error(
                f"[{self.worker_id}] Job missing required keys: {e}",
                exc_info=True
            )
            if post_id:
                self.db.fail_item(post_id, f"Missing required job keys: {e}")
            return

        start_time = time.time()

        try:
            logger.info(
                f"⚙️ [{self.worker_id}] Processing {platform} job {post_id} "
                f"from URL: {url}"
            )
            
            # Step 1: Determine appropriate downloader
            downloader = None
            if platform == "instagram":
                downloader = self.insta_downloader
            elif platform == "twitter" and media_urls:
                downloader = self.twitter_downloader
                
            if media_urls and not downloader:
                raise ValueError(
                    f"Unknown platform '{platform}' with media. "
                    "No downloader available."
                )
            elif not media_urls and platform == "twitter":
                logger.info(
                    f"[{self.worker_id}] Text-only tweet, no downloader needed."
                )
            
            # Step 2: Run the processing pipeline (THE HEAVY WORK)
            final_report = self.pipeline.run(
                job=job,
                downloader=downloader,
            )

            # Handle skipped jobs (already processed)
            if (
                isinstance(final_report, dict)
                and final_report.get("status") == "skipped"
            ):
                logger.info(
                    f"⏩ [{self.worker_id}] Job {post_id} skipped (already processed)."
                )
                metadata = {
                    "worker_id": self.worker_id,
                    "note": "Skipped, already processed.",
                }
                self.db.complete_item(post_id, "Skipped", final_report, metadata)
                return

            # Validate report
            if not final_report or not isinstance(final_report, str):
                raise RuntimeError(
                    "Pipeline failed to return a valid summary report string."
                )

            # Step 3: Parse the report into structured data
            structured_data, hashtags = parse_report(final_report)

            # Step 4: Prepare metadata
            end_time = time.time()
            processing_time = round(end_time - start_time, 2)
            
            processing_metadata = {
                "worker_id": self.worker_id,
                "processing_time_sec": processing_time,
            }
            
            # Prepare vector store payload
            vector_payload = {
                "platform": platform,
                "url": url,
                "hashtags": hashtags,
                "upload_date": (
                    job.get("upload_date").isoformat() 
                    if job.get("upload_date") else None
                ),
                "post_type": job.get("post_type"),
                "likes": job.get("likes"),
                "view_count": job.get("view_count"),
                **processing_metadata
            }

            # Step 5: Store to vector database (non-blocking failure)
            vector_success = self._store_to_vector_db(
                post_id=post_id,
                text=final_report,  # Full summary text for embedding
                metadata=vector_payload
            )
            
            if not vector_success:
                logger.warning(
                    f"[{self.worker_id}] Vector storage failed for {post_id}, "
                    "but continuing with MongoDB update (source of truth)"
                )
            
            # Step 6: Complete in MongoDB (primary storage - this must succeed)
            self.db.complete_item(
                post_id, 
                final_report, 
                structured_data, 
                processing_metadata, 
                hashtags
            )
            
            # Log final status
            status_icon = "✅" if vector_success else "⚠️"
            vector_status = "✓" if vector_success else "✗"
            logger.info(
                f"{status_icon} [{self.worker_id}] Job {post_id} completed in "
                f"{processing_time}s (MongoDB: ✓, Vector: {vector_status})"
            )

        except Exception as e:
            error_msg = f"Job {post_id} failed: {e}"
            logger.error(
                f"❌ [{self.worker_id}] {error_msg}",
                exc_info=True
            )
            if post_id:
                self.db.fail_item(post_id, str(e))

    def close(self) -> None:
        """Clean up resources when worker shuts down."""
        logger.info(f"Closing resources for worker {self.worker_id}...")
        if self.vector_store:
            self.vector_store.close()
        logger.info(f"Worker {self.worker_id} resources closed.")


def cleanup_stuck_jobs_and_temp_files() -> None:
    """
    Janitor process: cleans up stuck jobs and temporary files.
    """
    logger.info("🧹 Running janitor process...")
    
    db = Database()
    db.cleanup_stuck_items(timeout_hours=1)
    db.cleanup_stuck_jobs(timeout_hours=1)
    db.clear_expired_jobs(days_old=15)

    # Temp directory cleanup
    temp_dir = Config.TEMP_DIR

    # Ensure temp directory exists before trying to clean it
    if not os.path.isdir(temp_dir):
        logger.warning(
            f"🧹 Janitor: TEMP_DIR '{temp_dir}' does not exist. "
            "Skipping temp file cleanup."
        )
        return

    # Files/directories to preserve (session data, cookies, etc.)
    preserve = {"session.json", "accounts.db", "x_cookies.json"}
    
    cleaned_count = 0
    failed_count = 0
    
    try:
        for entry in os.listdir(temp_dir):
            if entry in preserve:
                continue
                
            entry_path = os.path.join(temp_dir, entry)
            try:
                if os.path.isfile(entry_path) or os.path.islink(entry_path):
                    os.remove(entry_path)
                    logger.debug(f"🧹 Removed temp file: {entry_path}")
                    cleaned_count += 1
                elif os.path.isdir(entry_path):
                    shutil.rmtree(entry_path)
                    logger.debug(f"🧹 Removed temp directory: {entry_path}")
                    cleaned_count += 1
            except Exception as e:
                logger.warning(f"🧹 Failed to remove {entry_path}: {e}")
                failed_count += 1
    
    except Exception as e:
        logger.error(f"🧹 Janitor error listing temp directory: {e}", exc_info=True)
        return
    
    logger.info(
        f"🧹 Janitor complete: cleaned {cleaned_count} items, "
        f"{failed_count} failures"
    )