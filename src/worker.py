import time
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.database.db import Database
from src.pipeline import run_pipeline
from src.extractors.report_parser import parse_report
from src.config import logger, Config
from src.processors.image import ImageProcessor
from src.processors.video import VideoProcessor
from src.notifier.telegram_service import TelegramService

from src.fetchers.instagram import InstagramDownloader
from src.processors.audio import AudioProcessor
from src.processors.evaluator import Evaluator
from src.summarizers.final_summarizer import FinalSummarizer
import shutil


class WorkerService:
    """
    The "Factory Worker" service. Processes one 'pending' job at a time.
    """

    def __init__(self):
        self.db = Database()
        self.telegram_service = TelegramService()
        self.worker_id = f"worker_{os.getpid()}"
        self.downloader = InstagramDownloader()
        self.evaluator = Evaluator()
        self.summarizer = FinalSummarizer()
        self.audio_processor = AudioProcessor()
        self.image_processor = ImageProcessor()
        self.video_processor = VideoProcessor()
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
        except Exception as e:
            logger.error(f"Job dict missing required keys: {e}")
            return

        start_time = time.time()

        try:
            logger.info(f"⚙️ [{self.worker_id}] Processing job {post_id} for URL: {url}")

            # Step 1: Run the full pipeline (THE HEAVY WORK)
            final_report = run_pipeline(
                job=job,
                audio_processor=self.audio_processor,
                video_processor=self.video_processor,
                image_processor=self.image_processor,
                downloader=self.downloader,
                evaluator=self.evaluator,
                summarizer=self.summarizer,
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
            metadata = {
                "worker_id": self.worker_id,
                "processing_time_sec": round(end_time - start_time, 2),
            }

            self.db.complete_item(
                post_id, final_report, structured_data, metadata, hashtags
            )
            logger.info(
                f"✅ [{self.worker_id}] Job {post_id} completed in {metadata['processing_time_sec']}s."
            )

            try:
                completed_job_data = {
                    **job,
                    "structured_summary": structured_data,
                    "hashtags": hashtags,
                }
                logger.info(
                    f"Sending Telegram notification for completed job {post_id}."
                )
                self.telegram_service.send_pipeline_completion_message(
                    completed_job_data
                )
            except Exception as e:
                logger.error(f"Telegram notification failed (but job is complete): {e}")

        except Exception as e:
            error_msg = f"Job {post_id} failed: {e}"
            logger.error(f"❌ [{self.worker_id}] {error_msg}", exc_info=True)
            self.db.fail_item(post_id, str(e))


def cleanup_stuck_jobs_and_temp_files():
    logger.info("Running janitor process to find stuck jobs and clean temp files...")
    db = Database()
    db.cleanup_stuck_items(timeout_hours=1)

    temp_dir = Config.TEMP_DIR
    for entry in os.listdir(temp_dir):
        entry_path = os.path.join(temp_dir, entry)
        if entry == "session.json":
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

if __name__ == "__main__":
    logger.info("Starting a single worker run...")
    
    # 1. Validate config first
    logger.info("Validating configuration...")
    Config.validate()
    logger.info("Configuration valid.")

    # 2. Run the janitor process first
    # (This is a good idea before a worker run)
    cleanup_stuck_jobs_and_temp_files()

    # 3. Instantiate and run the worker
    worker = WorkerService()
    worker.run_once()
    
    logger.info("Worker run finished.")