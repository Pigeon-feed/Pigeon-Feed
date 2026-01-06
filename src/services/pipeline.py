import os
import time
import shutil
from pathlib import Path
from typing import Dict, Any, List, Optional
from dataclasses import dataclass

from src.config import logger
from src.fetchers.base import BaseDownloader, DownloadManifest
from src.processors.image import ImageProcessor
from src.processors.video import VideoProcessor
from src.processors.audio import AudioProcessor
from src.processors.evaluator import Evaluator
from src.summarizers.final_summarizer import FinalSummarizer


@dataclass
class ProcessingServices:
    """
    A simple container to bundle all processing services.
    This simplifies dependency injection.
    """
    video: VideoProcessor
    image: ImageProcessor
    audio: AudioProcessor
    evaluator: Evaluator
    summarizer: FinalSummarizer


class PipelineOrchestrator:
    """
    This class replaces the `run_pipeline` function.
    
    It orchestrates the flow of a job from download to final report,
    using a DownloadManifest as the contract for media files.
    """

    def __init__(self, services: ProcessingServices):
        self.services = services
        self.manifest: Optional[DownloadManifest] = None

    def run(
        self, job: Dict[str, Any], downloader: Optional[BaseDownloader]
    ) -> str:
        """
        Main entry point. Runs the full pipeline for a job.
        
        This method handles the top-level try/except/finally block
        to ensure cleanup is always performed.
        """
        self.manifest = None # Reset manifest for this run
        start_time = time.time()

        try:
            # --- STEP 1: Handle Text-Only Fast Path ---
            if job.get("platform") == "twitter" and not job.get("media_urls"):
                logger.info("Text-only tweet fast path", extra={
                    "job_id": job.get("_id"),
                    "platform": "twitter",
                    "pipeline_stage": "text_only",
                    "event_category": "job_lifecycle"
                })
                return self._handle_text_only(job)

            # --- STEP 2: Handle Media-Based Content ---
            logger.info("Media processing pipeline started", extra={
                "job_id": job.get("_id"),
                "source_url": job.get("source_url"),
                "pipeline_stage": "media_processing",
                "event_category": "job_lifecycle"
            })
            return self._handle_media_post(job, downloader)

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Pipeline processing failed", extra={
                "job_id": job.get("_id"),
                "source_url": job.get("source_url"),
                "pipeline_stage": job.get("platform"),
                "duration_ms": duration_ms,
                "event_category": "job_lifecycle",
                "status": "failed"
            })
            raise # Re-raise for the worker to catch and fail the job

        finally:
            # --- FINAL STEP: Cleanup ---
            duration_ms = (time.time() - start_time) * 1000
            logger.info("Cleanup started", extra={
                "job_id": job.get("_id"),
                "duration_ms": duration_ms,
                "event_category": "job_lifecycle",
                "pipeline_stage": "cleanup"
            })
                
            self._cleanup(self.manifest)
            logger.info("Cleanup completed", extra={
                "job_id": job.get("_id"),
                "event_category": "job_lifecycle",
                "pipeline_stage": "cleanup",
                "status": "success"
            })

    def _handle_text_only(self, job: Dict[str, Any]) -> str:
        """Processes a text-only tweet."""
        summary_data = {"caption": job.get("text_content", "")}
        logger.info("Sending text-only content to summarizer", extra={
            "job_id": job.get("_id"),
            "pipeline_stage": "summarization",
            "event_category": "job_lifecycle"
        })
        final_report = self.services.summarizer.process(summary_data)
        
        if not final_report:
             raise RuntimeError("Final summarization failed for text-only post.")
        return final_report

    def _handle_media_post(
        self, job: Dict[str, Any], downloader: Optional[BaseDownloader]
    ) -> str:
        """Downloads and processes a media post."""
        start_time = time.time()
        
        if not downloader:
            raise ValueError(f"Job {job['_id']} has media but no downloader was provided.")

        # --- Download (Returns the new manifest) ---
        self.manifest = downloader.download(job)
        if not self.manifest:
            raise RuntimeError("Download failed, manifest was None.")
        
        logger.info("Content downloaded", extra={
            "job_id": job.get("_id"),
            "folder_path": self.manifest.folder_path,
            "pipeline_stage": "download",
            "event_category": "job_lifecycle",
            "status": "success"
        })

        # --- Build Summary Data (using the manifest) ---
        summary_data = self._build_summary_data(job, self.manifest)

        # --- Final Summarization ---
        duration_ms = (time.time() - start_time) * 1000
        logger.info("Pipeline processing complete", extra={
            "job_id": job.get("_id"),
            "pipeline_stage": "summarization",
            "duration_ms": duration_ms,
            "summary_keys": list(summary_data.keys()),
            "event_category": "job_lifecycle"
        })
        
        final_report = self.services.summarizer.process(summary_data)
        if not final_report:
            raise RuntimeError("Final summarization failed. No report generated.")
            
        return final_report

    def _build_summary_data(
        self, job: Dict[str, Any], manifest: DownloadManifest
    ) -> Dict[str, Any]:
        """Orchestrates all processors based on the manifest content."""
        summary_data = {}

        # 1. Caption
        summary_data["caption"] = self._extract_caption(
            manifest, job.get("text_content", "")
        )

        # 2. Images
        image_summary = self._process_images(manifest.image_paths)
        if image_summary:
            summary_data["image_summary"] = image_summary

        # 3. Videos
        video_results = self._process_videos(manifest.video_paths)
        if video_results:
            summary_data.update(video_results)
            
        logger.info("Summary data built", extra={
            "job_id": job.get("_id"),
            "summary_keys": list(summary_data.keys()),
            "pipeline_stage": "content_processing",
            "event_category": "job_lifecycle",
            "status": "success"
        })

        return summary_data

    def _extract_caption(self, manifest: DownloadManifest, job_text: str) -> str:
        """
        Extracts caption from the manifest's caption_path.
        Falls back to the job's text_content if not found.
        """
        caption = job_text # Default to job text
        
        if manifest.caption_path and Path(manifest.caption_path).exists():
            try:
                file_caption = Path(manifest.caption_path).read_text(encoding="utf-8")
                caption = file_caption or job_text
                logger.info("Caption extracted from file", extra={
                    "caption_path": manifest.caption_path,
                    "pipeline_stage": "text_extraction",
                    "event_category": "content_processing",
                    "status": "success"
                })
            except Exception as e:
                logger.warning("Failed to read caption file", extra={
                    "caption_path": manifest.caption_path,
                    "pipeline_stage": "text_extraction",
                    "event_category": "content_processing",
                    "status": "failed"
                })
        else:
            logger.info("Using job text as caption", extra={
                "pipeline_stage": "text_extraction",
                "event_category": "content_processing"
            })
            
        return caption.strip()

    def _process_images(self, image_paths: List[str]) -> Optional[str]:
        """
        Processes a list of image paths.
        NOTE: This assumes `image_processor.process` now accepts a List[str].
              If it still expects a folder path, use `self.manifest.folder_path`.
        """
        if not image_paths:
            logger.info("No images to process", extra={
                "pipeline_stage": "image_processing",
                "event_category": "content_processing"
            })
            return None

        logger.info("Image processing started", extra={
            "image_count": len(image_paths),
            "pipeline_stage": "image_processing",
            "event_category": "content_processing"
        })
        try:
            # Assuming image_processor is updated to take a list of paths
            # If not, change this to:
            # image_summary_text = self.services.image.process(self.manifest.folder_path)
            image_summary_text = self.services.image.process(image_paths) 
            
            if image_summary_text:
                logger.info("Image processing completed", extra={
                    "image_count": len(image_paths),
                    "pipeline_stage": "image_processing",
                    "event_category": "content_processing",
                    "status": "success"
                })
                return image_summary_text
            else:
                logger.warning("Image processing returned no summary", extra={
                    "image_count": len(image_paths),
                    "pipeline_stage": "image_processing",
                    "event_category": "content_processing",
                    "status": "no_output"
                })
                return None
        except Exception as e:
            logger.exception("Image processing failed", extra={
                "image_count": len(image_paths),
                "pipeline_stage": "image_processing",
                "event_category": "content_processing",
                "status": "failed"
            })
            return None

    def _process_videos(self, video_paths: List[str]) -> Optional[Dict[str, Any]]:
        """
        Processes a list of video paths, including audio and evaluation.
        """
        if not video_paths:
            logger.info("No videos found in manifest", extra={"service": "PipelineOrchestrator", "event_category": "content_processing", "pipeline_stage": "video_processing"})
            return None

        logger.info("Videos found; starting processing loop", extra={"service": "PipelineOrchestrator", "event_category": "content_processing", "pipeline_stage": "video_processing", "video_count": len(video_paths)})
        audio_transcripts = []
        video_summaries = []

        for i, video_path in enumerate(video_paths):
            logger.info("Processing video", extra={"service": "PipelineOrchestrator", "event_category": "content_processing", "pipeline_stage": "video_processing", "index": i + 1, "total": len(video_paths), "video_name": Path(video_path).name})
            speech_ratio = 0.0

            # 5a. Process Audio (Now fully encapsulated!)
            try:
                # This one call does: extract, pre-check, transcribe, cleanup
                audio_result = self.services.audio.process(video_path) 
                
                if audio_result and audio_result.get("transcript"):
                    audio_transcripts.append(audio_result["transcript"])
                    speech_ratio = audio_result.get("speech_ratio", 0.0)
                    logger.info("Transcription complete", extra={"service": "PipelineOrchestrator", "event_category": "content_processing", "pipeline_stage": "audio_processing", "speech_ratio": round(speech_ratio, 2)})
                else:
                    logger.warning("Audio processing failed or yielded no transcript", extra={"service": "PipelineOrchestrator", "event_category": "content_processing", "pipeline_stage": "audio_processing", "video_name": Path(video_path).name})
            except Exception as e:
                 logger.error(f"Audio processing failed for {video_path}: {e}", exc_info=True)

            # 5b. Evaluate & Process Video Frames
            try:
                evaluation = self.services.evaluator.decide(str(video_path), audio_result)
                logger.info("Evaluator decision", extra={"service": "PipelineOrchestrator", "event_category": "content_processing", "pipeline_stage": "evaluation", "decision": evaluation.get("decision"), "reason": evaluation.get("reason")})

                if evaluation["decision"]:
                    video_summary = self.services.video.process(str(video_path))
                    if video_summary:
                        video_summaries.append(video_summary)
                        logger.info("Visual summary generated for video", extra={"service": "PipelineOrchestrator", "event_category": "content_processing", "pipeline_stage": "video_processing"})
                    else:
                        logger.warning("Video processor ran but returned no summary", extra={"service": "PipelineOrchestrator", "event_category": "content_processing", "pipeline_stage": "video_processing"})
                else:
                    logger.info("Skipping visual summarization based on evaluation.")
            except Exception as e:
                 logger.error(f"Video/Evaluator processing failed for {video_path}: {e}", exc_info=True)

        # Build final dictionary
        results = {}
        if audio_transcripts:
            results["audio_transcripts"] = audio_transcripts
        if video_summaries:
            results["video_summaries"] = video_summaries
            
        return results if results else None

    def _cleanup(self, manifest: Optional[DownloadManifest]):
        """
        Cleans up the downloaded media folder.
        No longer needs to clean up audio files.
        """
        if manifest and manifest.folder_path:
            folder_to_delete = manifest.folder_path
            if os.path.exists(folder_to_delete):
                try:
                    shutil.rmtree(folder_to_delete)
                    logger.info(f"✅ Successfully cleaned up download directory: {folder_to_delete}", extra={"service": "PipelineOrchestrator", "event_category": "cleanup", "folder_path": folder_to_delete, "status": "success"})
                except Exception as e:
                        logger.warning("Cleanup failed for download directory", extra={"service": "PipelineOrchestrator", "event_category": "cleanup", "folder_path": folder_to_delete, "error_details": str(e)})
        else:
                    logger.info("No manifest or folder path found; nothing to clean up", extra={"service": "PipelineOrchestrator", "event_category": "cleanup"})