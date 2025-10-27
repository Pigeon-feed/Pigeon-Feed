# import time
# import os
# import google.generativeai as genai
# from src.database.db import Database
# from src.pipeline import run_pipeline
# from src.extractors.report_parser import parse_report
# from src.config import logger, Config
# from src.processors.image import ImageProcessor
# from src.processors.video import VideoProcessor
# from src.notifier.telegram import TelegramService

# from src.fetchers.instagram import InstagramDownloader
# from src.processors.audio import AudioProcessor
# from src.processors.evaluator import Evaluator
# from src.summarizers.final_summarizer import FinalSummarizer

# genai.configure(api_key=Config.GOOGLE_API_KEY)


# class WorkerService:
#     """
#     The "Factory Worker" service. Processes one 'pending' job at a time.
#     """

#     def __init__(self):
#         self.db = Database()
#         self.telegram_service = TelegramService()
#         self.worker_id = f"worker_{os.getpid()}"
#         self.downloader = InstagramDownloader()
#         self.audio_processor = AudioProcessor()
#         self.evaluator = Evaluator()
#         self.summarizer = FinalSummarizer()
#         shared_gemini_model = genai.GenerativeModel("gemini-2.0-flash-lite")
#         self.image_processor = ImageProcessor(gemini_model=shared_gemini_model)
#         self.video_processor = VideoProcessor(gemini_model=shared_gemini_model)
#         logger.info(f"Worker {self.worker_id} initialized.")

#     def run_once(self):
#         """Claims and processes a single pending item from the database queue."""
#         job = self.db.claim_pending_item()
#         if not job:
#             logger.info(f"[{self.worker_id}] No pending jobs found. Resting.")
#             return

#         logger.info(f"job type: {type(job)}")
#         # logger.info(f"job contents: {job}")
#         try:
#             post_id = job["_id"]
#             url = job["source_url"]
#         except Exception as e:
#             logger.error(f"Job dict missing required keys: {e}")
#             return

#         start_time = time.time()

#         try:
#             logger.info(f"⚙️ [{self.worker_id}] Processing job {post_id} for URL: {url}")

#             # Step 1: Run the full pipeline (THE HEAVY WORK)
#             final_report = run_pipeline(
#                 job=job,
#                 audio_processor=self.audio_processor,
#                 video_processor=self.video_processor,
#                 image_processor=self.image_processor,
#                 downloader=self.downloader,
#                 evaluator=self.evaluator,
#                 summarizer=self.summarizer,
#             )

#             # This is great handling for skipping!
#             if (
#                 isinstance(final_report, dict)
#                 and final_report.get("status") == "skipped"
#             ):
#                 logger.info(f"⏩ Job {post_id} was skipped. Marking as complete.")
#                 metadata = {
#                     "worker_id": self.worker_id,
#                     "note": "Skipped, already processed.",
#                 }
#                 self.db.complete_item(post_id, "Skipped", final_report, metadata)
#                 return

#             if not final_report or not isinstance(final_report, str):
#                 raise RuntimeError(
#                     "Pipeline failed to return a valid summary report string."
#                 )

#             # Step 2: Parse the report
#             structured_data = parse_report(final_report)

#             # Step 3: Record metadata and complete
#             end_time = time.time()
#             metadata = {
#                 "worker_id": self.worker_id,
#                 "processing_time_sec": round(end_time - start_time, 2),
#             }

#             self.db.complete_item(post_id, final_report, structured_data, metadata)
#             logger.info(
#                 f"✅ [{self.worker_id}] Job {post_id} completed in {metadata['processing_time_sec']}s."
#             )

#             try:
#                 completed_job_data = {**job, "structured_summary": structured_data}
#                 logger.info(f"Sending Telegram notification for completed job {post_id}. And here are the data: {completed_job_data}")
#                 self.telegram_service.send_pipeline_completion_message(
#                     completed_job_data
#                 )
#             except Exception as e:
#                 logger.error(f"Telegram notification failed (but job is complete): {e}")

#         except Exception as e:
#             error_msg = f"Job {post_id} failed: {e}"
#             logger.error(f"❌ [{self.worker_id}] {error_msg}", exc_info=True)
#             self.db.fail_item(post_id, str(e))




import time
import os
import google.generativeai as genai  # Keep this import for other processors
from src.database.db import Database
from src.pipeline import run_pipeline
from src.extractors.report_parser import parse_report
from src.config import logger, Config
from src.processors.image import ImageProcessor
from src.processors.video import VideoProcessor
from src.notifier.telegram_service import TelegramService  # Fixed import path

from src.fetchers.instagram import InstagramDownloader
from src.processors.audio import AudioProcessor
from src.processors.evaluator import Evaluator
from src.summarizers.final_summarizer import FinalSummarizer

# --- REMOVED ---
# We no longer configure a single global key.
# genai.configure(api_key=Config.GOOGLE_API_KEY)


class WorkerService:
    """
    The "Factory Worker" service. Processes one 'pending' job at a time.
    """

    def __init__(self):
        self.db = Database()
        self.telegram_service = TelegramService()
        self.worker_id = f"worker_{os.getpid()}"

        # --- API Key Rotation Setup ---
        try:
            # 1. Read the list of keys from your config
            # (Assumes you changed GOOGLE_API_KEY to GOOGLE_API_KEYS in config.py)
            self.api_keys = [key.strip() for key in Config.GOOGLE_API_KEYS.split(',')]
            if not self.api_keys or all(k == "" for k in self.api_keys):
                raise ValueError("GOOGLE_API_KEYS is empty.")
        except Exception:
            logger.critical("FATAL: GOOGLE_API_KEYS not set or invalid in .env/config.py")
            raise ValueError("GOOGLE_API_KEYS not set or invalid in .env/config.py")

        # 2. Pass the list of keys to all processors that use the API
        self.downloader = InstagramDownloader()
        self.audio_processor = AudioProcessor(api_keys=self.api_keys)
        self.evaluator = Evaluator()  # This uses local tesseract, no keys needed
        self.summarizer = FinalSummarizer(api_keys=self.api_keys)
        
        # 3. We no longer use a single shared model, as it prevents key rotation.
        #    Each processor will create its own model instance with a rotated key.
        self.image_processor = ImageProcessor(api_keys=self.api_keys)
        self.video_processor = VideoProcessor(api_keys=self.api_keys)
        
        logger.info(f"Worker {self.worker_id} initialized with API key rotation.")

    def run_once(self):
        """Claims and processes a single pending item from the database queue."""
        job = self.db.claim_pending_item()
        if not job:
            logger.info(f"[{self.worker_id}] No pending jobs found. Resting.")
            return

        logger.info(f"job type: {type(job)}")
        # logger.info(f"job contents: {job}")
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

            # Step 2: Parse the report (now also gets hashtags)
            structured_data, hashtags = parse_report(final_report)

            # Step 3: Record metadata and complete
            end_time = time.time()
            metadata = {
                "worker_id": self.worker_id,
                "processing_time_sec": round(end_time - start_time, 2),
            }

            # --- FIXED ---
            # Now passing hashtags to the database
            self.db.complete_item(
                post_id, final_report, structured_data, metadata, hashtags
            )
            logger.info(
                f"✅ [{self.worker_id}] Job {post_id} completed in {metadata['processing_time_sec']}s."
            )

            try:
                # --- FIXED ---
                # Now adding hashtags to the notification data
                completed_job_data = {
                    **job, 
                    "structured_summary": structured_data,
                    "hashtags": hashtags
                }
                logger.info(f"Sending Telegram notification for completed job {post_id}.")
                self.telegram_service.send_pipeline_completion_message(
                    completed_job_data
                )
            except Exception as e:
                logger.error(f"Telegram notification failed (but job is complete): {e}")

        except Exception as e:
            error_msg = f"Job {post_id} failed: {e}"
            logger.error(f"❌ [{self.worker_id}] {error_msg}", exc_info=True)
            self.db.fail_item(post_id, str(e))
