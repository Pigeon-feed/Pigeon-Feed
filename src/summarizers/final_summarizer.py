import google.generativeai as genai
from typing import Dict, Any, Optional
from src.config import Config
from src.logging_config import get_category_logger

# Use a category logger for summarizer logs
logger = get_category_logger("summarizer")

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
            logger.info("Final Summarizer initialized with Gemini 2.0 Flash.")
        except Exception as e:
            logger.error(
                f"Failed to configure Google Gemini client for FinalSummarizer: {e}"
            )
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
            logger.error("FinalSummarizer model not initialized. Cannot process.")
            return None

        logger.info("Starting final synthesis of all collected data...")

        # 1. Format the input dictionary into a single text block
        user_content = self._prepare_input_text(summary_data)
        if not user_content.strip():
            logger.warning("No content to summarize. The input data was empty.")
            return "No content was provided to summarize."

        # 2. Construct the prompt for the API call
        prompt = [SYSTEM_PROMPT, "Here is the data you need to analyze:", user_content]

        # 3. Make the API call
        try:
            response = self.model.generate_content(prompt)
            logger.info("✅ Final analytical report generated successfully.")
            return response.text.strip()
        except Exception as e:
            logger.error(f"Final summary generation failed: {e}")
            return None


"""
Turn on agent mode and ChatGPT can take action for you—research, plan, and get things done while you browse.


### Core Summary
OpenAI is previewing "agent mode," branded as "ChatGPT Atlas," which enables ChatGPT to take proactive actions within a web browser to fulfill user requests. This functionality allows the AI to understand natural language prompts, plan multi-step tasks, and execute them by interacting with web applications like e-commerce sites, effectively performing research, planning, and task completion while the user browses. This feature is currently available for Plus, Pro, and Business users.

### Technical Insights
*   **Agentic AI Framework:** The core technology is an "agent mode" for ChatGPT, indicating a sophisticated framework for task decomposition, planning, and execution based on user intent.
*   **Browser Integration & Automation:** A key capability is the seamless integration with web browsers, allowing ChatGPT to interact with web pages and applications (e.g., Instacart for shopping) to perform actions like searching, navigating, and presumably adding items to a cart.
*   **Natural Language to Action:** The system translates natural language requests (e.g., "grab the usual beach-day stuff") into specific, actionable steps and then executes those steps across web interfaces.
*   **Permission-Based Execution:** The AI explicitly asks for user permission ("Would you like me to use your browser to work on this?") before taking actions, suggesting a focus on user control and safety.
*   **Target Audience:** The feature is rolled out for Plus, Pro, and Business users, indicating a premium offering likely leveraging advanced underlying models and infrastructure.

### Developer Perspective
*   **Experimentation Path:** Developers interested in building similar agentic capabilities could explore OpenAI's Assistant API for multi-turn conversations and function calling, coupled with browser automation libraries like Playwright or Selenium. Alternatively, they might look into building custom browser extensions that interface with an LLM backend.
*   **Problem Solved:** This technology addresses the problem of fragmented workflows and context switching by allowing users to initiate complex, multi-application tasks with a single natural language prompt. It automates repetitive web-based actions, freeing up developer time for more complex problem-solving.
*   **Potential APIs/Libraries:** While not explicitly stated, this likely involves advanced prompt engineering or fine-tuning of large language models (like GPT-4), combined with sophisticated web scraping/interaction libraries and a robust "tool-use" orchestration layer. The "browser to work on this" implies a direct programmatic control over the user's browser session.
*   **Unique Advantages:** The primary advantage is a highly intuitive, natural language interface for complex automation, requiring minimal technical expertise from the end-user. The "in-browser" execution makes it powerful for real-world tasks. Potential limitations include security concerns of giving an AI direct browser access, the complexity of robust error handling across diverse web interfaces, and the "hallucination" challenge inherent in LLMs which could lead to incorrect actions.

### Broader Impact
This development represents a significant leap from conversational AI to truly actionable AI. By enabling autonomous, browser-based actions, ChatGPT Atlas moves closer to becoming a personal digital assistant capable of high-level task completion rather than just information retrieval. This trend towards "agentic computing" will profoundly impact productivity tools, user interfaces, and the way we interact with the digital world, hinting at a future where AI handles more complex, multi-step workflows across applications.

### Hashtags
#AgenticAI #BrowserAutomation #ChatGPT
"""
