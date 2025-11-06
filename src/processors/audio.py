import os
import google.generativeai as genai
from src.config import logger, Config
from typing import Optional, Dict
from pathlib import Path

from moviepy.editor import VideoFileClip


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
        api_key = Config.get_current_api_key() 

        if not isinstance(api_key, str) or not api_key:
            raise ValueError("Google API Key must be a non-empty string.")

        genai.configure(api_key=api_key)
        self.model = genai.GenerativeModel("gemini-2.0-flash-lite") # Using gemini-2.0-flash-lite as in your other file
        if self.model:
            logger.info("AudioProcessor initialized with Gemini model.")
        else:
            logger.error("AudioProcessor received no Gemini model!")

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

            # --- Step 5: Generate Content ---
            logger.info("Making API call to Gemini for translation...")
            response = self.model.generate_content(prompt_parts)
            
            # candidates will be empty.
            if not response.candidates:
                logger.warning("Gemini returned no candidates. Likely no speech (or only music) in audio.")
                return {"transcript": None, "speech_ratio": 0.0}

            english_transcript = response.text.strip()

            if not english_transcript:
                logger.warning("Translation resulted in an empty string (no speech detected).")
                return {"transcript": None, "speech_ratio": 0.0}

            logger.info("Successfully generated English transcript.")

            # We now send a 1.0 ratio to signal to the Evaluator
            return {
                "transcript": english_transcript,
                "speech_ratio": 1.0, 
                "detected_language": None,
            }

        except Exception as e:
            logger.error(
                f"Error during Gemini transcription/translation: {e}", exc_info=True
            )
            return None # This will propagate to the Evaluator as None

        finally:
            # --- Step 6: Cleanup ---
            if gemini_audio_file:
                try:
                    genai.delete_file(gemini_audio_file.name)
                    logger.info(
                        f"Cleaned up uploaded Gemini file: {gemini_audio_file.name}"
                    )
                except Exception as e:
                    logger.warning(
                        f"Could not delete uploaded Gemini file {gemini_audio_file.name}: {e}"
                    )

            self._cleanup_local_audio(local_audio_path)