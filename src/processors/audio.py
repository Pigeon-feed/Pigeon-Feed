import os
import google.generativeai as genai
from src.config import logger, Config
from typing import Optional, Dict
from pydub import AudioSegment
from pydub.silence import detect_nonsilent


class AudioProcessor:
    """
    A class to handle audio processing: speech detection, transcription,
    and translation to English using the Google Gemini API.
    It performs pre-checks to avoid processing silent audio.
    """

    def __init__(self):
        """
        Initializes the processor with a pre-configured Gemini model.
        """
        genai.configure(api_key=Config.GOOGLE_API_KEY)
        self.model = genai.GenerativeModel("gemini-2.0-flash-lite")
        if self.model:
            logger.info("AudioProcessor initialized with Gemini model.")
        else:
            logger.error("AudioProcessor received no Gemini model!")

    def _estimate_speech_ratio(
        self, audio_path: str, silence_thresh: float = -35.0, min_silence_len: int = 500
    ) -> float:
        """
        Estimates the ratio of speech to total duration using pydub.
        """
        try:
            audio = AudioSegment.from_file(audio_path)
            nonsilent_ranges = detect_nonsilent(
                audio, min_silence_len=min_silence_len, silence_thresh=silence_thresh
            )
            speech_duration_ms = sum(end - start for start, end in nonsilent_ranges)
            total_duration_ms = len(audio)
            ratio = (
                speech_duration_ms / total_duration_ms if total_duration_ms > 0 else 0.0
            )
            logger.info(f"Estimated speech ratio (pre-transcription): {ratio:.2f}")
            return ratio
        except Exception as e:
            logger.error(f"Error estimating speech ratio: {e}")
            return 0.0

    def _has_speech(self, audio_path: str, threshold: float = -35.0) -> bool:
        """
        Detects if the audio contains any sound above a simple loudness threshold.
        """
        try:
            audio = AudioSegment.from_file(audio_path)
            loudness = audio.dBFS
            logger.info(
                f"Audio loudness: {loudness:.2f} dBFS. Threshold: {threshold} dBFS."
            )
            return loudness != float("-inf") and loudness > threshold
        except Exception as e:
            logger.error(f"Could not analyze audio for speech detection: {e}")
            return False

    def process(self, audio_path: str) -> Optional[Dict]:
        """
        Runs the full pipeline: pre-checks, upload, and transcription/translation.
        """
        logger.info(f"Starting audio processing for: {audio_path}")

        if not self.model:
            logger.error("Gemini model is not initialized. Cannot process audio.")
            return None

        if not os.path.exists(audio_path):
            logger.error(f"Audio file not found: {audio_path}")
            return None

        # --- Pre-checks (using pydub) ---
        if not self._has_speech(audio_path):
            logger.warning("No clear speech detected. Skipping transcription.")
            return {"transcript": None, "speech_ratio": 0.0}

        speech_ratio_estimate = self._estimate_speech_ratio(audio_path)
        if speech_ratio_estimate < 0.2:
            logger.warning(
                f"Low speech ratio ({speech_ratio_estimate:.2f}) detected. Skipping transcription."
            )
            return {"transcript": None, "speech_ratio": speech_ratio_estimate}

        audio_file = None
        try:
            # --- 1. Upload Audio to Gemini ---
            logger.info(f"Uploading audio file: {audio_path}")
            audio_file = genai.upload_file(path=audio_path)
            logger.info("Audio file uploaded successfully.")

            # --- 2. Prepare Prompt (UPDATED) ---
            # This prompt now unconditionally demands an English translation.
            prompt_parts = [
                "You are an expert audio translation service.",
                "Your task is to process the following audio file.",
                "Regardless of the language spoken in the audio (including Telugu, Hindi, or any other), you MUST provide the English translation.",
                "If the speech is already in English, just provide the English transcription.",
                "Your output must be ONLY the final translated English text, with no other commentary, preamble, or labels (like 'English Translation:').",
                audio_file,
            ]

            # --- 3. Generate Content ---
            logger.info("Making API call to Gemini for translation...")
            response = self.model.generate_content(prompt_parts)

            english_transcript = response.text.strip()

            if not english_transcript:
                logger.warning("Translation resulted in an empty string.")
                return {"transcript": None, "speech_ratio": speech_ratio_estimate}

            logger.info("Successfully generated English transcript.")

            return {
                "transcript": english_transcript,
                "speech_ratio": speech_ratio_estimate,
                "detected_language": None,  # As you noted, Gemini does not return this
            }

        except Exception as e:
            logger.error(f"Error during Gemini transcription/translation: {e}")
            return None

        finally:
            # --- 4. Clean up ---
            if audio_file:
                try:
                    genai.delete_file(audio_file.name)
                    logger.info(f"Cleaned up uploaded file: {audio_file.name}")
                except Exception as e:
                    logger.warning(
                        f"Could not delete uploaded file {audio_file.name}: {e}"
                    )
