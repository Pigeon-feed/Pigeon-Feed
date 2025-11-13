import time
import os
from src.database.db import Database
from src.services.pipeline import ProcessingServices, PipelineOrchestrator
from src.extractors.report_parser import parse_report
from src.config import logger, Config
from src.processors.image import ImageProcessor
from src.processors.video import VideoProcessor

from src.fetchers.instagram import InstagramDownloader
from src.fetchers.twitter import TwitterDownloader
from src.processors.audio import AudioProcessor
from src.processors.evaluator import Evaluator
from src.summarizers.final_summarizer import FinalSummarizer
from src.database.vector_store import VectorStore
import shutil


class WorkerService:
    """
    The "Factory Worker" service. Processes one 'pending' job at a time.
    """

    def __init__(self):
        self.db = Database()
        self.worker_id = f"worker_{os.getpid()}"
        self.insta_downloader = InstagramDownloader()
        self.twitter_downloader = TwitterDownloader()
        
        services = ProcessingServices(
            video=VideoProcessor(),
            image=ImageProcessor(),
            audio=AudioProcessor(),
            evaluator=Evaluator(),
            summarizer=FinalSummarizer(),
        )
        
        self.pipeline = PipelineOrchestrator(services)
        self.vector_store = VectorStore()
        
        logger.info(f"Worker {self.worker_id} initialized.")

    def run_once(self):
        """Claims and processes a single pending item from the database queue."""
        job = self.db.claim_pending_item()
        if not job:
            logger.info(f"[{self.worker_id}] No pending jobs found. Resting.")
            return

        logger.info(f"job type: {type(job)}")
        try:
            post_id = job["_id"]
            url = job["source_url"]
            platform = job.get("platform")
            media_urls = job.get("media_urls", [])
        except Exception as e:
            logger.error(f"Job dict missing required keys: {e}")
            return

        start_time = time.time()

        try:
            logger.info(f"⚙️ [{self.worker_id}] Processing {platform} job {post_id} for URL: {url}")
            downloader = None
            if platform == "instagram":
                downloader = self.insta_downloader
            elif platform == "twitter" and media_urls:
                downloader = self.twitter_downloader
                
            if media_urls and not downloader:
                raise ValueError(f"Unknown platform '{platform}' with media. No downloader available.")
            elif not media_urls and platform == "twitter":
                logger.info("Passing text-only tweet to pipeline (no downloader).")
            
            # Step 1: Run the full pipeline (THE HEAVY WORK)
            final_report = self.pipeline.run(
                job=job,
                downloader=downloader,
            )

            # This is great handling for skipping!
            if (
                isinstance(final_report, dict)
                and final_report.get("status") == "skipped"
            ):
                logger.info(f"⏩ Job {post_id} was skipped. Marking as complete.")
                metadata = {
                    "worker_id": self.worker_id,
                    "note": "Skipped, already processed.",
                }
                self.db.complete_item(post_id, "Skipped", final_report, metadata)
                return

            if not final_report or not isinstance(final_report, str):
                raise RuntimeError(
                    "Pipeline failed to return a valid summary report string."
                )

            # Step 2: Parse the report
            structured_data, hashtags = parse_report(final_report)

            # Step 3: Record metadata and complete
            end_time = time.time()
            processing_metadata = {
                "worker_id": self.worker_id,
                "processing_time_sec": round(end_time - start_time, 2),
            }
            
            vector_payload = {
                "platform": platform,
                "url": url,
                "hashtags": hashtags,
                "upload_date": job.get("upload_date").isoformat() if job.get("upload_date") else None,
                "post_type": job.get("post_type"),
                "likes": job.get("likes"),
                "view_count": job.get("view_count"),
                **processing_metadata
            }

            self.vector_store.store_processed_data(
                post_id=post_id,
                text=final_report,
                metadata=vector_payload
            )
            
            self.db.complete_item(
                post_id, final_report, structured_data, processing_metadata, hashtags
            )
            
            logger.info(
                f"✅ [{self.worker_id}] Job {post_id} completed and stored in {processing_metadata['processing_time_sec']}s."
            )

        except Exception as e:
            error_msg = f"Job {post_id} failed: {e}"
            logger.error(f"❌ [{self.worker_id}] {error_msg}", exc_info=True)
            self.db.fail_item(post_id, str(e))


def cleanup_stuck_jobs_and_temp_files():
    logger.info("Running janitor process to find stuck jobs and clean temp files...")
    db = Database()
    db.cleanup_stuck_items(timeout_hours=1)
    db.cleanup_stuck_jobs(timeout_hours=1)
    db.clear_expired_jobs(days_old=15)

    temp_dir = Config.TEMP_DIR
    for entry in os.listdir(temp_dir):
        entry_path = os.path.join(temp_dir, entry)
        if entry == "session.json" or entry == "accounts.db" or entry == "x_cookies.json":
            continue
        try:
            if os.path.isfile(entry_path) or os.path.islink(entry_path):
                os.remove(entry_path)
                logger.info(f"Removed temp file: {entry_path}")
            elif os.path.isdir(entry_path):
                shutil.rmtree(entry_path)
                logger.info(f"Removed temp directory: {entry_path}")
        except Exception as e:
            logger.warning(f"Failed to remove {entry_path}: {e}")
