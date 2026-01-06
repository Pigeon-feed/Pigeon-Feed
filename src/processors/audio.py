import os
import time
import google.generativeai as genai
from src.config import logger, Config
from typing import Optional, Dict
from pathlib import Path
from google.api_core import exceptions
from moviepy.editor import VideoFileClip

try:
    from src.notifier.bot_api_client import BotApiClient
except ImportError:
    logger.warning("Could not import BotApiClient. Critical alerts will be disabled.")
    class BotApiClient:
        def send_all_api_keys_exhausted_alert(self):
            return False

class AudioProcessor:
    """
    A class to handle the full audio processing pipeline:
    1. Extract audio from video
    2. Transcribe and Translate to English (via Gemini)
    3. Clean up all temporary files.
    
    Pre-checks for speech are now handled by the Gemini API itself
    to avoid false positives from music.
    """

    def __init__(self):
        """
        Initializes the processor with a pre-configured Gemini model.
        """
        self.model = None
        self._configure_model()
        
    def _configure_model(self):
        """
        Configures or re-configures the Gemini model with the current API key.
        """
        api_key = Config.get_current_api_key()
        if not isinstance(api_key, str) or not api_key:
            raise ValueError("Google API Key must be a non-empty string.")
        
        genai.configure(api_key=api_key)
        self.model = genai.GenerativeModel("gemini-2.0-flash-lite")
        if self.model:
            logger.info("AudioProcessor configured successfully", extra={
                "service": "AudioProcessor",
                "model": "gemini-2.0-flash-lite",
                "event_category": "initialization"
            })
        else:
            logger.error("Failed to configure Gemini model", extra={
                "service": "AudioProcessor",
                "event_category": "initialization",
                "status": "failed"
            })


    def _extract_audio(self, video_path: str) -> Optional[str]:
        """
        Extracts an audio track from a video file if one exists.
        """
        start_time = time.time()
        audio_path_obj = Path(video_path).with_suffix(".wav")
        audio_path = str(audio_path_obj)
        clip = None

        try:
            clip = VideoFileClip(video_path)
            if clip.audio:
                clip.audio.write_audiofile(
                    audio_path,
                    codec="pcm_s16le",
                    fps=44100,
                    logger=None,  # Suppress moviepy stdout spam
                )
                duration_ms = (time.time() - start_time) * 1000
                logger.info("Audio extracted successfully", extra={
                    "service": "AudioProcessor",
                    "audio_path": audio_path,
                    "event_category": "media_processing",
                    "pipeline_stage": "processing",
                    "duration_ms": duration_ms,
                    "status": "success"
                })
                return audio_path
            else:
                duration_ms = (time.time() - start_time) * 1000
                logger.warning("Video has no audio track", extra={
                    "service": "AudioProcessor",
                    "video_path": video_path,
                    "event_category": "media_processing",
                    "pipeline_stage": "processing",
                    "duration_ms": duration_ms
                })
                return None

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Audio extraction failed", extra={
                "service": "AudioProcessor",
                "video_path": video_path,
                "event_category": "media_processing",
                "pipeline_stage": "processing",
                "duration_ms": duration_ms,
                "status": "failed"
            })
            return None

        finally:
            if clip:
                clip.close()

    def _cleanup_local_audio(self, audio_path: str):
        """
        Safely removes the temporary local audio file.
        """
        if audio_path and os.path.exists(audio_path):
            try:
                os.remove(audio_path)
                logger.info("Local audio file cleaned up", extra={
                    "service": "AudioProcessor",
                    "audio_path": audio_path,
                    "event_category": "cleanup"
                })
            except Exception as e:
                logger.warning("Failed to delete local audio file", extra={
                    "service": "AudioProcessor",
                    "audio_path": audio_path,
                    "error": str(e),
                    "event_category": "cleanup"
                })


    def process(self, video_path: str) -> Optional[Dict]:
        """
        Runs the full pipeline: extract, upload, and transcribe.
        This is the only public method the pipeline should call.
        """
        start_time = time.time()
        logger.info("Starting audio processing", extra={
            "service": "AudioProcessor",
            "video_path": video_path,
            "event_category": "media_processing",
            "pipeline_stage": "processing"
        })

        if not self.model:
            logger.error("Gemini model is not initialized, cannot process audio", extra={
                "service": "AudioProcessor",
                "event_category": "media_processing",
                "pipeline_stage": "processing",
                "status": "failed"
            })
            return None

        if not os.path.exists(video_path):
            logger.error("Video file not found", extra={
                "service": "AudioProcessor",
                "video_path": video_path,
                "event_category": "media_processing",
                "pipeline_stage": "processing",
                "status": "failed"
            })
            return None

        local_audio_path = None
        gemini_audio_file = None
        backoff_delay_seconds = 20


        try:
            # --- Step 1: Extract Audio ---
            local_audio_path = self._extract_audio(video_path)
            if not local_audio_path:
                logger.warning("Audio extraction failed or no audio track", extra={
                    "service": "AudioProcessor",
                    "video_path": video_path,
                    "event_category": "media_processing",
                    "pipeline_stage": "processing"
                })
                return {"transcript": None, "speech_ratio": 0.0}

            # --- Step 3: Upload Audio to Gemini ---
            logger.info("Uploading audio to Gemini", extra={
                "service": "AudioProcessor",
                "audio_path": local_audio_path,
                "event_category": "media_processing",
                "pipeline_stage": "processing"
            })
            gemini_audio_file = genai.upload_file(path=local_audio_path)
            logger.info("Audio uploaded to Gemini successfully", extra={
                "service": "AudioProcessor",
                "file_name": gemini_audio_file.name,
                "event_category": "media_processing",
                "pipeline_stage": "processing"
            })

            # --- Step 4: Prepare Prompt ---
            prompt_parts = [
                "You are an expert audio translation service.",
                "Your task is to process the following audio file.",
                "Regardless of the language spoken in the audio (including Telugu, Hindi, or any other), you MUST provide the English translation.",
                "If the speech is already in English, just provide the English transcription.",
                "If the audio contains NO SPEECH or is ONLY MUSIC, you must return an empty string.",
                "Your output must be ONLY the final translated English text, with no other commentary, preamble, or labels (like 'English Translation:').",
                gemini_audio_file,
            ]

            max_retries = len(Config.GEMINI_API_KEYS)
            keys_are_available = max_retries > 0

            for attempt in range(max_retries):
                try:
                    logger.info("Calling Gemini API for audio translation", extra={
                        "service": "AudioProcessor",
                        "attempt": attempt + 1,
                        "max_retries": max_retries,
                        "event_category": "media_processing",
                        "pipeline_stage": "processing"
                    })
                    response = self.model.generate_content(prompt_parts)
                    
                    if not response.candidates:
                        logger.warning("Gemini returned no candidates, likely no speech", extra={
                            "service": "AudioProcessor",
                            "event_category": "media_processing",
                            "pipeline_stage": "processing"
                        })
                        return {"transcript": None, "speech_ratio": 0.0}

                    english_transcript = response.text.strip()
                    duration_ms = (time.time() - start_time) * 1000
                    logger.info("Audio processing completed successfully", extra={
                        "service": "AudioProcessor",
                        "attempt": attempt + 1,
                        "transcript_length": len(english_transcript) if english_transcript else 0,
                        "event_category": "media_processing",
                        "pipeline_stage": "processing",
                        "duration_ms": duration_ms,
                        "status": "success"
                    })
                    return {
                        "transcript": english_transcript or None,
                        "speech_ratio": 1.0 if english_transcript else 0.0,
                    }
                
                except exceptions.ResourceExhausted as e:
                    logger.warning("Gemini API rate limit hit, switching keys", extra={
                        "service": "AudioProcessor",
                        "attempt": attempt + 1,
                        "event_category": "media_processing",
                        "pipeline_stage": "processing",
                        "error": str(e)
                    })
                    logger.info("Backing off before retrying", extra={
                        "service": "AudioProcessor",
                        "backoff_seconds": backoff_delay_seconds,
                        "event_category": "media_processing"
                    })
                    time.sleep(backoff_delay_seconds)
                    backoff_delay_seconds *= 2

                    if not Config.switch_to_next_api_key():
                        logger.critical("All Gemini API keys exhausted for AudioProcessor", extra={
                            "service": "AudioProcessor",
                            "event_category": "api_exhaustion"
                        })
                        keys_are_available = False
                        break 
                    
                    self._configure_model()
                    if not self.model:
                        logger.error("Failed to reconfigure model", extra={
                            "service": "AudioProcessor",
                            "event_category": "media_processing",
                            "status": "failed"
                        })
                        break
                
                except Exception as e:
                    logger.exception("Unexpected error during audio transcription", extra={
                        "service": "AudioProcessor",
                        "attempt": attempt + 1,
                        "event_category": "media_processing",
                        "pipeline_stage": "processing",
                        "status": "failed"
                    })
                    break
            
            if not keys_are_available:
                logger.info("Triggering all API keys exhausted alert", extra={
                    "service": "AudioProcessor",
                    "event_category": "api_exhaustion"
                })
                api_client = BotApiClient()
                if api_client.send_all_api_keys_exhausted_alert():
                    logger.info("API keys exhausted alert sent successfully", extra={
                        "service": "AudioProcessor",
                        "event_category": "api_exhaustion",
                        "status": "success"
                    })
                else:
                    logger.error("Failed to send API keys exhausted alert", extra={
                        "service": "AudioProcessor",
                        "event_category": "api_exhaustion",
                        "status": "failed"
                    })
            
            duration_ms = (time.time() - start_time) * 1000
            logger.error("Audio processing failed after all retries", extra={
                "service": "AudioProcessor",
                "event_category": "media_processing",
                "pipeline_stage": "processing",
                "duration_ms": duration_ms,
                "status": "failed"
            })
            return None

        finally:
            if gemini_audio_file:
                try:
                    genai.delete_file(gemini_audio_file.name)
                    logger.info("Gemini file cleaned up", extra={
                        "service": "AudioProcessor",
                        "file_name": gemini_audio_file.name,
                        "event_category": "cleanup"
                    })
                except Exception as e:
                    logger.warning("Could not delete Gemini file", extra={
                        "service": "AudioProcessor",
                        "file_name": gemini_audio_file.name,
                        "error": str(e),
                        "event_category": "cleanup"
                    })
            self._cleanup_local_audio(local_audio_path)