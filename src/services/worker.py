import time
import os
import torch
import shutil
from typing import Optional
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
from src.database.vector_store import VectorStore, VectorStoreError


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
                logger.warning("VectorStore health check failed", extra={
                    "worker_name": self.worker_id,
                    "service": "VectorStore",
                    "event_category": "initialization"
                })
        except Exception as e:
            logger.exception("Failed to initialize VectorStore", extra={
                "worker_name": self.worker_id,
                "service": "VectorStore",
                "event_category": "initialization",
                "status": "failed"
            })
            self.vector_store = None
        
        logger.info("Worker initialized", extra={
            "worker_name": self.worker_id,
            "event_category": "initialization",
            "status": "success"
        })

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
            logger.error("VectorStore not available for embedding storage", extra={
                "worker_name": self.worker_id,
                "job_id": post_id,
                "service": "VectorStore",
                "event_category": "storage",
                "status": "failed"
            })
            return False
        
        try:
            logger.debug("Storing embedding", extra={
                "worker_name": self.worker_id,
                "job_id": post_id,
                "event_category": "storage"
            })
            
            # This is a blocking, CPU-bound operation - safe in thread pool
            success = self.vector_store.store_processed_data(
                post_id=post_id,
                text=text,
                metadata=metadata
            )
            return success
            
        except VectorStoreError as e:
            # Vector store operation failed (network, rate-limit, validation)
            logger.error("Vector storage failed", extra={
                "worker_name": self.worker_id,
                "job_id": post_id,
                "service": "VectorStore",
                "event_category": "storage",
                "status": "failed"
            })
            # DON'T fail the entire job - MongoDB is source of truth
            return False
            
        except Exception as e:
            # Unexpected error
            logger.exception("Unexpected error during vector storage", extra={
                "worker_name": self.worker_id,
                "job_id": post_id,
                "service": "VectorStore",
                "event_category": "storage",
                "status": "failed"
            })
            return False

    def run_once(self) -> None:
        """
        Claims and processes a single pending item from the database queue.
        This is the main worker loop called by the scheduler every 20 minutes.
        """
        # Step 0: Try to claim a job
        job = self.db.claim_pending_item()
        if not job:
            logger.info("No pending jobs available", extra={
                "worker_name": self.worker_id,
                "event_category": "job_lifecycle",
                "pipeline_stage": "discovery"
            })
            return
        
        post_id: Optional[str] = None
        try:
            # Extract job details
            post_id = job["_id"]
            url = job["source_url"]
            platform = job.get("platform")
            media_urls = job.get("media_urls", [])
            
        except KeyError as e:
            logger.exception("Job missing required fields", extra={
                "worker_name": self.worker_id,
                "event_category": "job_lifecycle",
                "status": "failed"
            })
            if post_id:
                self.db.fail_item(post_id, f"Missing required job keys: {e}")
            return

        start_time = time.time()

        try:
            logger.info("Job processing started", extra={
                "job_id": post_id,
                "worker_name": self.worker_id,
                "platform": platform,
                "source_url": url,
                "has_media": bool(media_urls),
                "event_category": "job_lifecycle",
                "pipeline_stage": "processing"
            })
            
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
                logger.info("Text-only content detected", extra={
                    "job_id": post_id,
                    "worker_name": self.worker_id,
                    "platform": platform,
                    "event_category": "job_lifecycle"
                })
            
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
                logger.info("Job skipped (already processed)", extra={
                    "job_id": post_id,
                    "worker_name": self.worker_id,
                    "event_category": "job_lifecycle",
                    "status": "skipped"
                })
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
            logger.info("Job processing completed", extra={
                "job_id": post_id,
                "worker_name": self.worker_id,
                "duration_ms": processing_time * 1000,
                "vector_store_status": "success" if vector_success else "failed",
                "mongodb_status": "success",
                "event_category": "job_lifecycle",
                "status": "success"
            })

        except Exception as e:
            logger.exception("Job processing failed", extra={
                "job_id": post_id,
                "worker_name": self.worker_id,
                "duration_ms": (time.time() - start_time) * 1000,
                "event_category": "job_lifecycle",
                "status": "failed"
            })
            if post_id:
                self.db.fail_item(post_id, str(e))

    def close(self) -> None:
        """Clean up resources when worker shuts down."""
        logger.info("Worker shutdown started", extra={
            "worker_name": self.worker_id,
            "event_category": "shutdown"
        })
        if self.vector_store:
            self.vector_store.close()
        logger.info("Worker shutdown completed", extra={
            "worker_name": self.worker_id,
            "event_category": "shutdown",
            "status": "success"
        })


def cleanup_stuck_jobs_and_temp_files() -> None:
    """
    Janitor process: cleans up stuck jobs and temporary files.
    """
    logger.info("Janitor process started", extra={
        "event_category": "maintenance"
    })
    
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
        logger.exception("Janitor failed to list temp directory", extra={
            "event_category": "maintenance",
            "status": "failed"
        })
        return
    
    logger.info(
        f"🧹 Janitor complete: cleaned {cleaned_count} items, "
        f"{failed_count} failures"
    )