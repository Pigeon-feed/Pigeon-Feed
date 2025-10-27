# import os
# import whisper
# import torch
# from src.config import logger
# from typing import Optional, Dict
# from pydub import AudioSegment
# from pydub.silence import detect_nonsilent

# class AudioProcessor:
#     """
#     A class to handle audio processing: speech detection, transcription,
#     and translation directly to English. It dynamically selects the Whisper model
#     based on the detected language and calculates the speech presence ratio.
#     """
#     def __init__(self):
#         """
#         Initializes the processor. Models are loaded dynamically and cached to be efficient.
#         """
#         self.models = {}
#         self.device = "cuda" if torch.cuda.is_available() else "cpu"
#         logger.info(f"AudioProcessor initialized. Models will be loaded on demand on '{self.device}'.")

#     def _get_model(self, model_size: str):
#         """
#         Private method to load a Whisper model into memory if not already cached.
#         This avoids reloading models from disk repeatedly.
#         """
#         if model_size not in self.models:
#             logger.info(f"Loading Whisper model '{model_size}'...")
#             self.models[model_size] = whisper.load_model(model_size, device=self.device)
#             logger.info(f"Whisper model '{model_size}' loaded successfully.")
#         return self.models[model_size]
    
#     def _estimate_speech_ratio(self, audio_path: str, silence_thresh: float = -35.0, min_silence_len: int = 500) -> float:
#         try:
#             audio = AudioSegment.from_file(audio_path)
#             nonsilent_ranges = detect_nonsilent(audio, min_silence_len=min_silence_len, silence_thresh=silence_thresh)
#             speech_duration_ms = sum(end - start for start, end in nonsilent_ranges)
#             total_duration_ms = len(audio)
#             ratio = speech_duration_ms / total_duration_ms if total_duration_ms > 0 else 0.0
#             logger.info(f"Estimated speech ratio (pre-transcription): {ratio:.2f}")
#             return ratio
#         except Exception as e:
#             logger.error(f"Error estimating speech ratio: {e}")
#             return 0.0

#     def _has_speech(self, audio_path: str, threshold: float = -35.0) -> bool:
#         """
#         Private method to detect if the audio contains speech.
#         """
#         try:
#             audio = AudioSegment.from_file(audio_path)
#             loudness = audio.dBFS
#             logger.info(f"Audio loudness: {loudness:.2f} dBFS. Threshold: {threshold} dBFS.")
#             return loudness != float('-inf') and loudness > threshold
#         except Exception as e:
#             logger.error(f"Could not analyze audio for speech detection: {e}")
#             return False

#     def process(self, audio_path: str) -> Optional[Dict]:
#         """
#         Runs the full, I/O-optimized pipeline.
#         """
#         logger.info(f"Starting audio processing for: {audio_path}")
#         if not os.path.exists(audio_path):
#             logger.error(f"Audio file not found: {audio_path}")
#             return None

#         # --- Pre-checks (still fine to load twice here, as they are fast checks) ---
#         if not self._has_speech(audio_path):
#             logger.warning("No clear speech detected. Skipping transcription.")
#             return {"transcript": None, "speech_ratio": 0.0}

#         speech_ratio_estimate = self._estimate_speech_ratio(audio_path)
#         if speech_ratio_estimate < 0.2:
#             logger.info("Low speech ratio detected, skipping transcription.")
#             return {"transcript": None, "speech_ratio": speech_ratio_estimate}

#         try:
#             # --- Load Audio ONCE ---
#             # This handles resampling to 16kHz for Whisper
#             audio = whisper.load_audio(audio_path)

#             # Get total duration in seconds from the numpy array
#             total_duration_s = audio.shape[0] / whisper.audio.SAMPLE_RATE

#             # --- Language Detection ---
#             detection_model = self._get_model("base")
#             mel = whisper.log_mel_spectrogram(whisper.pad_or_trim(audio)).to(detection_model.device)
#             _, lang_probs = detection_model.detect_language(mel)
#             detected_language = max(lang_probs, key=lang_probs.get)
#             logger.info(f"Detected language: {detected_language}")

#             # --- Model Selection ---
#             model_size = "small" if detected_language == "en" else "medium"
#             task_type = "transcribe" if detected_language == "en" else "translate"
#             transcription_model = self._get_model(model_size)
#             logger.info(f"Using '{model_size}' model for {task_type} task.")

#             # --- Transcribe from the in-memory audio array ---
#             result = transcription_model.transcribe(
#                 audio,  # <--- Pass the loaded audio array, NOT the path
#                 task=task_type,
#                 temperature=0.0,
#                 beam_size=5,
#                 verbose=False
#             )

#             english_transcript = result.get("text", "").strip()

#             # --- Calculate accurate speech ratio from segments ---
#             speech_duration_s = sum(
#                 seg.get("end", 0) - seg.get("start", 0)
#                 for seg in result.get("segments", [])
#             )
#             speech_ratio = (speech_duration_s / total_duration_s) if total_duration_s > 0 else 0
#             logger.info(f"Speech ratio calculated: {speech_ratio:.2f}")

#             if not english_transcript:
#                 logger.warning("Transcription resulted in an empty string.")
#                 return {"transcript": None, "speech_ratio": speech_ratio}

#             logger.info("Successfully generated transcript.")
#             return {
#                 "transcript": english_transcript,
#                 "speech_ratio": speech_ratio,
#                 "detected_language": detected_language
#             }

#         except Exception as e:
#             logger.error(f"Error during transcription/translation: {e}")
#             return None



import os
import random
import mimetypes
import google.generativeai as genai
from src.config import logger
from typing import Optional, Dict, List
from pydub import AudioSegment
from pydub.silence import detect_nonsilent

# This is the prompt we designed. It handles all your rules.
GEMINI_AUDIO_PROMPT = """
You are an expert transcription and translation service.
You will be given an audio file. Your task is to transcribe the speech it contains.
Follow these rules:
1.  If the spoken language is English, provide an accurate English transcription.
2.  If the spoken language is Telugu or Hindi, TRANSLATE it into a clear, accurate English transcription.
3.  If the audio contains a mix of languages (e.g., Telugu and English), translate all non-English parts to English and combine them into one coherent transcript.
4.  If the audio contains no speech, just music or noise, return the single word: [NOSPEECH]
"""

class AudioProcessor:
    """
    A class to handle audio processing using the Gemini API.
    It performs speech detection locally to save API costs and handles
    transcription and translation (Telugu/Hindi -> English) in a single API call.
    """
    def __init__(self, api_keys: List[str]):
        """
        Initializes the processor with a list of Gemini API keys for rotation.
        """
        if not api_keys:
            raise ValueError("AudioProcessor requires at least one API key.")
        self.api_keys = api_keys
        self.gemini_model_name = "gemini-1.5-flash"  # Or your preferred model
        logger.info(f"AudioProcessor initialized with Gemini API and {len(api_keys)} keys.")

    def _get_gemini_model(self) -> genai.GenerativeModel:
        """
        Selects a random API key and configures a Gemini model instance for this call.
        """
        chosen_key = random.choice(self.api_keys)
        genai.configure(api_key=chosen_key)
        return genai.GenerativeModel(self.gemini_model_name)
    
    def _estimate_speech_ratio(self, audio_path: str, silence_thresh: float = -35.0, min_silence_len: int = 500) -> float:
        """
        (Kept from your original code)
        Estimates the ratio of speech to silence locally using pydub.
        This is our "Smart Gate" to prevent unnecessary API calls.
        """
        try:
            audio = AudioSegment.from_file(audio_path)
            nonsilent_ranges = detect_nonsilent(audio, min_silence_len=min_silence_len, silence_thresh=silence_thresh)
            speech_duration_ms = sum(end - start for start, end in nonsilent_ranges)
            total_duration_ms = len(audio)
            ratio = speech_duration_ms / total_duration_ms if total_duration_ms > 0 else 0.0
            logger.info(f"Estimated speech ratio (pre-transcription): {ratio:.2f}")
            return ratio
        except Exception as e:
            logger.error(f"Error estimating speech ratio: {e}")
            return 0.0

    def process(self, audio_path: str) -> Optional[Dict]:
        """
        Runs the full, cost-optimized pipeline using Gemini.
        """
        logger.info(f"Starting audio processing for: {audio_path}")
        if not os.path.exists(audio_path):
            logger.error(f"Audio file not found: {audio_path}")
            return None

        # --- "Smart Gating" (Your Cost-Saver) ---
        # We use your local _estimate_speech_ratio to decide if an API call is worth it.
        speech_ratio_estimate = self._estimate_speech_ratio(audio_path)
        
        if speech_ratio_estimate < 0.1: # You can adjust this threshold
            logger.info(f"Low speech ratio ({speech_ratio_estimate:.2f}). Skipping API call.")
            # Return the *exact* format your pipeline.py expects
            return {"transcript": None, "speech_ratio": speech_ratio_estimate}

        try:
            # --- 1. Get a Gemini model with a rotated key ---
            model = self._get_gemini_model()

            # --- 2. Upload the file to the API ---
            logger.info(f"Uploading audio file: {audio_path}")
            # Let's give the file a clearer name for the API
            display_name = os.path.basename(audio_path)
            audio_file = genai.upload_file(path=audio_path, display_name=display_name)
            
            # --- 3. Make the single, efficient API call ---
            logger.info("Calling Gemini API for transcription/translation...")
            response = model.generate_content([GEMINI_AUDIO_PROMPT, audio_file])

            english_transcript = response.text.strip()

            # Handle the [NOSPEECH] case
            if english_transcript == "[NOSPEECH]":
                logger.warning("API determined there was no speech.")
                return {"transcript": None, "speech_ratio": speech_ratio_estimate}

            if not english_transcript:
                logger.warning("Transcription resulted in an empty string.")
                return {"transcript": None, "speech_ratio": speech_ratio_estimate}

            logger.info("Successfully generated transcript via Gemini API.")
            
            # --- 4. Return the exact dictionary structure ---
            # This is why you will have NO conflicts.
            return {
                "transcript": english_transcript,
                "speech_ratio": speech_ratio_estimate,
                "detected_language": None  # This field is no longer needed, as the prompt handles translation
            }

        except Exception as e:
            logger.error(f"Error during Gemini transcription/translation: {e}")
            return None