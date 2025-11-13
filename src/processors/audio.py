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
            logger.info("AudioProcessor configured with Gemini model.")
        else:
            logger.error("Failed to configure Gemini model in AudioProcessor!")


    def _extract_audio(self, video_path: str) -> Optional[str]:
        """
        Extracts an audio track from a video file if one exists.
        """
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
                logger.info(f"Successfully extracted audio to {audio_path}")
                return audio_path
            else:
                logger.warning(f"Video file has no audio track: {video_path}")
                return None

        except Exception as e:
            logger.error(f"Audio extraction failed for {video_path}: {e}")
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
                logger.info(f"Cleaned up local audio file: {audio_path}")
            except Exception as e:
                logger.warning(f"Failed to delete local audio file {audio_path}: {e}")


    def process(self, video_path: str) -> Optional[Dict]:
        """
        Runs the full pipeline: extract, upload, and transcribe.
        This is the only public method the pipeline should call.
        """
        logger.info(f"Starting full audio processing for video: {video_path}")

        if not self.model:
            logger.error("Gemini model is not initialized. Cannot process audio.")
            return None

        if not os.path.exists(video_path):
            logger.error(f"Video file not found: {video_path}")
            return None

        local_audio_path = None
        gemini_audio_file = None
        backoff_delay_seconds = 20


        try:
            # --- Step 1: Extract Audio ---
            local_audio_path = self._extract_audio(video_path)
            if not local_audio_path:
                logger.warning("Audio extraction failed or no audio track.")
                return {"transcript": None, "speech_ratio": 0.0}

            # --- Step 3: Upload Audio to Gemini ---
            logger.info(f"Uploading audio file: {local_audio_path}")
            gemini_audio_file = genai.upload_file(path=local_audio_path)
            logger.info("Audio file uploaded successfully to Gemini.")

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
                    logger.info(f"Making API call for audio translation (Attempt {attempt + 1}/{max_retries})...")
                    response = self.model.generate_content(prompt_parts)
                    
                    if not response.candidates:
                        logger.warning("Gemini returned no candidates. Likely no speech.")
                        return {"transcript": None, "speech_ratio": 0.0}

                    english_transcript = response.text.strip()
                    return {
                        "transcript": english_transcript or None,
                        "speech_ratio": 1.0 if english_transcript else 0.0,
                    }
                
                except exceptions.ResourceExhausted as e:
                    logger.warning(f"API key rate limit hit (429). Switching keys. Error: {e}")
                    logger.info(f"Backing off for {backoff_delay_seconds} seconds before retrying...")
                    time.sleep(backoff_delay_seconds)
                    backoff_delay_seconds *= 2

                    if not Config.switch_to_next_api_key():
                        logger.critical("ALL API KEYS ARE EXHAUSTED for AudioProcessor.")
                        keys_are_available = False
                        break 
                    
                    self._configure_model()
                    if not self.model:
                        logger.error("Failed to reconfigure model. Aborting.")
                        break
                
                except Exception as e:
                    logger.error(f"Error during Gemini transcription: {e}", exc_info=True)
                    break
            
            if not keys_are_available:
                logger.info("Triggering 'all API keys exhausted' alert for AudioProcessor...")
                api_client = BotApiClient()
                if api_client.send_all_api_keys_exhausted_alert():
                    logger.info("✅ 'All keys exhausted' alert sent successfully.")
                else:
                    logger.error("❌ Failed to send 'all keys exhausted' alert.")
            
            logger.error("Failed to transcribe audio after all retries.")
            return None

        finally:
            if gemini_audio_file:
                try:
                    genai.delete_file(gemini_audio_file.name)
                    logger.info(f"Cleaned up uploaded Gemini file: {gemini_audio_file.name}")
                except Exception as e:
                    logger.warning(f"Could not delete uploaded Gemini file {gemini_audio_file.name}: {e}")
            self._cleanup_local_audio(local_audio_path)