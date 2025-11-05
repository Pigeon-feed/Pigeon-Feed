import cv2
import pytesseract
import numpy as np
from src.config import logger
from typing import Optional, Dict

class Evaluator:
    """
    Evaluates video and audio metrics to decide if running the expensive
    visual summarizer is justified.
    
    This new logic prioritizes audio content and only runs visual
    processing if the visuals are essential (e.g., silent explainers
    or dense tutorials).
    """
    def __init__(
        self,
        # --- Visual Thresholds ---
        # The minimum % of frames that must have text to be considered "text-based"
        min_text_threshold: float = 0.2,
        # The % of frames that must have text to be considered a "tutorial"
        # (i.e., visuals are critical even with audio)
        visual_dependency_threshold: float = 0.4,
        
        # --- Audio Thresholds ---
        # The minimum speech-to-total-duration ratio
        min_speech_ratio_threshold: float = 0.4,
        # The minimum number of characters for a transcript to be "sufficient"
        min_transcript_length: int = 50,
        
        # --- Internal Settings ---
        min_text_length: int = 15,
        samples: int = 10
    ):
        self.min_text_threshold = min_text_threshold
        self.visual_dependency_threshold = visual_dependency_threshold
        self.min_speech_ratio_threshold = min_speech_ratio_threshold
        self.min_transcript_length = min_transcript_length
        self.min_text_length = min_text_length
        self.samples = samples
        logger.info("Evaluator initialized with new 'audio-first' logic.")

    def _evaluate_visuals(self, video_path: str) -> dict:
        """
        Private method to calculate visual metrics: text_ratio and scene_diversity.
        
        Note: scene_diversity is now only for logging, not for decision-making.
        """
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return {"text_ratio": 0, "scene_diversity": 0}

        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if frame_count == 0:
             return {"text_ratio": 0, "scene_diversity": 0}
             
        step = max(1, frame_count // self.samples)
        num_samples_to_take = self.samples if frame_count >= self.samples else frame_count

        text_frame_count = 0
        scene_diversity_scores = []
        prev_hist = None
        
        try:
            for i in range(num_samples_to_take):
                cap.set(cv2.CAP_PROP_POS_FRAMES, i * step)
                ret, frame = cap.read()
                if not ret: 
                    continue

                hist = cv2.calcHist([frame], [0, 1, 2], None, [8, 8, 8], [0, 256, 0, 256, 0, 256])
                cv2.normalize(hist, hist, alpha=0, beta=1, norm_type=cv2.NORM_MINMAX)
                if prev_hist is not None:
                    score = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA)
                    scene_diversity_scores.append(score)
                prev_hist = hist

                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
                text = pytesseract.image_to_string(thresh, config='--psm 6')
                if len(text.strip()) > self.min_text_length:
                    text_frame_count += 1
        finally:
            cap.release()

        avg_scene_diversity = np.mean(scene_diversity_scores) if scene_diversity_scores else 0
        text_presence_ratio = text_frame_count / num_samples_to_take if num_samples_to_take > 0 else 0
        
        return {
            "text_ratio": text_presence_ratio,
            "scene_diversity": avg_scene_diversity,
        }

    def decide(self, video_path: str, audio_result: Optional[Dict]) -> dict:
        """
        Makes a final decision based on both visual and audio metrics.
        
        Returns a dictionary with all metrics and the final decision.
        """
        # --- 1. Evaluate Visuals ---
        visual_metrics = self._evaluate_visuals(video_path)
        text_ratio = visual_metrics["text_ratio"]
        scene_diversity = visual_metrics["scene_diversity"] # For logging
        
        # --- 2. Evaluate Audio ---
        if audio_result:
            transcript = audio_result.get("transcript")
            speech_ratio = audio_result.get("speech_ratio", 0.0)
        else:
            transcript = None
            speech_ratio = 0.0

        has_transcript = bool(transcript and len(transcript) > self.min_transcript_length)
        has_high_speech = speech_ratio >= self.min_speech_ratio_threshold
        
        # "Good Audio" means we have a solid transcript to rely on
        has_good_audio = has_transcript and has_high_speech

        # "Good Visuals" means text is present on a notable number of frames
        has_min_visual_text = text_ratio >= self.min_text_threshold
        # "High Visuals" means text is a *critical* part of the video
        has_high_visual_text = text_ratio >= self.visual_dependency_threshold
        
        logger.info(
            f"Evaluation Metrics - Speech Ratio: {speech_ratio:.2f}, "
            f"Has Transcript: {has_transcript}, Text Presence: {text_ratio:.2f}, "
            f"(Scene Diversity: {scene_diversity:.2f})"
        )

        # --- 3. Stricter Decision Logic ---
        run_visual_summarizer = False
        reason = ""

        if has_high_visual_text:
            # Rule 1: High visual text (e.g., tutorial, coding video)
            # We run this REGARDLESS of audio. The visuals are critical.
            run_visual_summarizer = True
            reason = "High-density visual text detected. Visual summary is critical (e.g., tutorial)."
        
        elif has_min_visual_text and not has_good_audio:
            # Rule 2: Silent Explainer
            # There is some text, but no audio to explain it. Visuals are necessary.
            run_visual_summarizer = True
            reason = "Visual text detected, but no sufficient audio transcript. Visual summary is necessary."
        
        elif has_good_audio and not has_min_visual_text:
            # Rule 3: Talking Head / Podcast
            # We have a good transcript, and the visuals are just incidental.
            run_visual_summarizer = False
            reason = "Sufficient audio transcript found with low visual text. Audio is sufficient."
        
        else:
            # Rule 4: Low Info / Fluff
            # No good audio AND no significant visual text.
            run_visual_summarizer = False
            reason = "Low audio content and low visual text. Likely not informational."
            
        return {
            "decision": run_visual_summarizer,
            "reason": reason,
            **visual_metrics,
            "speech_ratio": speech_ratio,
            "has_good_audio": has_good_audio,
        }