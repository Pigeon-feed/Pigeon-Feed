import time
import google.generativeai as genai
from typing import Dict, Any, Optional
from src.config import logger, Config

# --- Merged and Refined System Prompt ---
# This combines the best elements of both your prompts into a single, effective instruction.
SYSTEM_PROMPT = """
You are an expert technology analyst and AI researcher with a deep understanding of software development, artificial intelligence, and emerging tech trends.

You will receive a structured set of data extracted from a single piece of social media content. This data may include a caption, an AI-generated summary of its images, an audio transcription and summaries of its video frames.

Your mission is to act like a human tech analyst: do not just summarize the visible content. Instead, you must synthesize the information, extract hidden value, identify trends, and generate insights specifically for a developer audience.

Follow these core principles for your analysis:

1.  **Synthesize, Don't Repeat:** Integrate information from all provided sources (caption, images, transcripts, video) into a cohesive understanding. Find the core message.
2.  **Extract Key Facts:** Identify the specific technology, model, tool, or framework being discussed. What is it, and what does it do?
3.  **Infer and Go Deeper (Think Like a Developer):** This is your most important task. Go beyond the provided text to answer:
    - How can a student, engineer, or researcher experiment with this technology?
    - What problem does it solve better than existing solutions?
    - Are there potential APIs, code libraries, or platforms involved?
    - What are its unique advantages or potential limitations?
4.  **Focus on Signal, Not Noise:** Ignore promotional language ("DM for link," "join our newsletter") and focus on the technical, meaningful points.
5.  **Provide a Forward-Looking Perspective:** Briefly explain why this development is significant and what it might indicate for future tech trends.

**Additionally, at the end of your output, generate 2 or 3 relevant hashtags based on the content type (e.g., news, learning, job post, etc.). The hashtags should be highly relevant and concise.**

Your final output must be structured exactly as follows, using Markdown for formatting:

### Core Summary
(A 3-4 sentence executive summary capturing the essence of the content.)

### Technical Insights
(Bulleted list of the key technical details, unique features, what makes the technology special and more.)

### Developer Perspective
(Bulleted list of practical applications, use-cases, and actionable steps for developers, students, or researchers.)

### Broader Impact
(A brief 2-3 sentence analysis on why this matters for the tech industry or the future.)

### Hashtags
(A list of 2 or 3 relevant hashtags, each starting with '#', separated by spaces.)
"""


class FinalSummarizer:
    """
    Synthesizes multimodal data into a final, developer-focused analytical report.
    """

    def __init__(self):
        try:
            api_key = Config.GEMINI_API_KEY_FINAL_SUMMARIZER

            if not isinstance(api_key, str) or not api_key:
                raise ValueError("Google API Key must be a non-empty string.")

            genai.configure(api_key=api_key)
            self.model = genai.GenerativeModel("gemini-2.0-flash")
            logger.info("FinalSummarizer initialized", extra={
                "service": "FinalSummarizer",
                "model": "gemini-2.0-flash",
                "event_category": "initialization",
                "status": "success"
            })
        except Exception as e:
            logger.exception("FinalSummarizer initialization failed", extra={
                "service": "FinalSummarizer",
                "event_category": "initialization",
                "status": "failed"
            })
            self.model = None

    def _prepare_input_text(self, summary_data: Dict[str, Any]) -> str:
        """Formats the summary dictionary into a clean string for the AI model."""
        content_blocks = []

        if summary_data.get("caption"):
            content_blocks.append("--- CAPTION ---\n" + summary_data["caption"])

        if summary_data.get("image_summary"):
            content_blocks.append(
                "--- IMAGE ANALYSIS ---\n" + summary_data["image_summary"]
            )

        if summary_data.get("audio_transcripts"):
            transcript_text = "\n".join(summary_data["audio_transcripts"])
            content_blocks.append("--- AUDIO TRANSCRIPTION ---\n" + transcript_text)

        if summary_data.get("video_summaries"):
            video_section = ["--- VIDEO FRAME SUMMARIES ---"]
            for i, summary in enumerate(summary_data["video_summaries"]):
                video_section.append(f"Frame Group {i + 1}:\n{summary}")
            content_blocks.append("\n".join(video_section))

        return "\n\n".join(content_blocks)

    def process(self, summary_data: Dict[str, Any]) -> Optional[str]:
        """
        Generates the final, structured summary from the aggregated data.

        Args:
            summary_data: A dictionary containing caption, image_summary, etc.

        Returns:
            A string containing the formatted analytical report, or None if an error occurs.
        """
        if not self.model:
            logger.error("FinalSummarizer model not initialized", extra={
                "service": "FinalSummarizer",
                "event_category": "processing",
                "status": "failed"
            })
            return None

        start_time = time.time()
        logger.info("Final synthesis started", extra={
            "service": "FinalSummarizer",
            "event_category": "processing",
            "pipeline_stage": "summarization"
        })

        # 1. Format the input dictionary into a single text block
        user_content = self._prepare_input_text(summary_data)
        if not user_content.strip():
            duration_ms = (time.time() - start_time) * 1000
            logger.warning("No content provided for summarization", extra={
                "service": "FinalSummarizer",
                "event_category": "processing",
                "status": "no_input",
                "duration_ms": duration_ms
            })
            return "No content was provided to summarize."

        # 2. Construct the prompt for the API call
        prompt = [SYSTEM_PROMPT, "Here is the data you need to analyze:", user_content]

        # 3. Make the API call
        try:
            response = self.model.generate_content(prompt)
            duration_ms = (time.time() - start_time) * 1000
            logger.info("Final synthesis completed", extra={
                "service": "FinalSummarizer",
                "event_category": "processing",
                "pipeline_stage": "summarization",
                "duration_ms": duration_ms,
                "status": "success"
            })
            return response.text.strip()
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Final synthesis failed", extra={
                "service": "FinalSummarizer",
                "event_category": "processing",
                "duration_ms": duration_ms,
                "status": "failed"
            })
            return None
