import time
import re
from datetime import datetime, timezone
import google.generativeai as genai
from google.ai.generativelanguage_v1beta.types import Content, Part
import html

from telegram.constants import ParseMode
from src.database.db import Database
from src.notifier.bot_api_client import BotApiClient
from src.config import Config
from src.logging_config import get_category_logger

# Use a category logger for digester logs
logger = get_category_logger("digester")


def serialize_gemini_history(history):
    """
    Converts Gemini chat history (Content objects) into a MongoDB-safe list of dicts.
    """
    serialized = []
    for item in history:
        try:
            # For Gemini Content objects
            role = getattr(item, "role", None)
            parts = []

            if hasattr(item, "parts"):
                for part in item.parts:
                    # Extract text or convert other types safely
                    text = getattr(part, "text", None)
                    if text is not None:
                        parts.append(text)
                    else:
                        parts.append(str(part))
            else:
                parts = [str(item)]

            serialized.append({"role": role, "parts": parts})
        except Exception as e:
            # fallback if any weird structure
            serialized.append({"role": "unknown", "parts": [str(item)]})
    return serialized


def deserialize_gemini_history(serialized_history):
    deserialized = []
    for entry in serialized_history:
        role = entry.get("role", "user")
        parts = [Part(text=p) for p in entry.get("parts", [])]
        deserialized.append(Content(role=role, parts=parts))
    return deserialized


class DigesterService:
    def __init__(self):
        """
        Initializes the DigesterService with a database connection, Telegram API client,
        and a pre-configured Gemini model with persistent chat session capability.
        """
        self.db = Database()
        self.api_client = BotApiClient()
        self.model = None
        self.chat_session = None

        try:
            api_key = Config.GEMINI_API_KEY_DIGEST
            if not isinstance(api_key, str) or not api_key:
                raise ValueError("Google API Key must be a non-empty string.")

            genai.configure(api_key=api_key)
            self.model = genai.GenerativeModel("gemini-2.5-flash")

            logger.info("✅ Gemini model initialized successfully.")

            # Try to restore previous chat session context if available
            saved_history = self.db.get_digestbot_chat_history()
            if saved_history:
                history = deserialize_gemini_history(saved_history)
                self.chat_session = self.model.start_chat(history=history)
                logger.info("💾 Restored previous DigestBot chat history.")
            else:
                self.chat_session = self.model.start_chat(history=[])
                logger.info("🆕 Started a fresh DigestBot chat session.")

        except Exception as e:
            logger.error(f"❌ Failed to initialize DigesterService: {e}", exc_info=True)

    def run_daily_digest(self):
        """
        Generates and sends the daily tech digest using a persistent Gemini chat session.
        """
        if not self.model or not self.chat_session:
            logger.error("Gemini model or chat session not initialized.")
            return

        logger.info("🚀 Starting daily digest run...")
        digest_doc_id = f"daily-digest-{int(time.time())}"

        try:
            # Step 1: Fetch undigested content
            items_to_digest = self.db.get_undigested_items_for_digest()

            if not items_to_digest:
                logger.info("No new items found for digest.")
                return

            logger.info(f"Found {len(items_to_digest)} new summaries for digest.")

            # Step 2: Prepare input for Gemini
            summaries_for_ai = [
                item.get("final_summary_report")
                for item in items_to_digest
                if item.get("final_summary_report")
            ]

            digest_prompt = self.create_synthesis_prompt(summaries_for_ai)

            # Step 3: Send to Gemini (persistent chat session)
            logger.info("Synthesizing digest content with Gemini...")
            response = self.chat_session.send_message(digest_prompt)
            final_digest_text = response.text.strip()
            logger.info("Digest synthesis complete.")

            # Step 4: Store chat history for persistence
            safe_history = serialize_gemini_history(self.chat_session.history)
            self.db.save_digestbot_chat_history(safe_history)
            logger.info("💾 Updated DigestBot chat history in database.")

            # Step 5: Store digest record
            item_ids = [item["_id"] for item in items_to_digest]
            self.db.digests.insert_one(
                {
                    "_id": digest_doc_id,
                    "created_at": datetime.now(timezone.utc),
                    "status": "generated",
                    "content_item_ids": item_ids,
                    "final_digest_markdown": final_digest_text,
                }
            )

            logger.info(f"✅ Digest record {digest_doc_id} stored in database.")
            logger.info(f"Digest Content:\n{final_digest_text}")
            # Step 6: Send to Telegram

            success = self.api_client.send_broadcast(
                message=final_digest_text, parse_mode=ParseMode.HTML
            )

            if not success:
                raise Exception("Failed to send digest broadcast to Telegram API.")

            logger.info("✅ Digest successfully sent to Telegram.")

            # Step 7: Mark items as digested and update digest status
            self.db.content_items.update_many(
                {"_id": {"$in": item_ids}}, {"$set": {"is_digested": True}}
            )

            self.db.digests.update_one(
                {"_id": digest_doc_id},
                {"$set": {"status": "sent", "sent_at": datetime.now(timezone.utc)}},
            )

            logger.info(f"✅ Digest {digest_doc_id} finalized and marked as sent.")

        except Exception as e:
            logger.error(f"❌ Failed to generate daily digest: {e}", exc_info=True)
            self.db.digests.update_one(
                {"_id": digest_doc_id},
                {
                    "$set": {
                        "status": "failed",
                        "error_message": str(e),
                        "created_at": datetime.now(timezone.utc),
                        "content_item_ids": [],
                    }
                },
                upsert=True,
            )

    def create_synthesis_prompt(self, summaries: list) -> str:
        """
        Creates a focused, context-aware synthesis prompt for Gemini.
        Produces deep insights, full coverage of stories, and human-style analysis.
        """
        summaries_text = "\n---\n".join(summaries)

        prompt = f"""
        You are *DigestBot*, an expert AI analyst who writes the *Daily Tech Digest* — 
        a quick, high-signal bulletin read by engineers, founders, and investors.

        Your mission: turn today's collected summaries into a tight, insightful digest that feels like 
        a smart friend in tech giving you the download over coffee — informed, sharp, and opinionated.

        ---

        **CORE DIRECTIVES**

        1. **Leverage past digests intelligently:**  
        You have access to previous Daily Tech Digest entries from this chat history.  
        Use them to identify ongoing trends, follow-ups, or recurring themes.  
        If today's updates connect to something from earlier this week, note that briefly  
        (e.g., “this builds on last week's wave of AI infra announcements”).  
        The goal is to give readers a sense of *continuity* and *momentum* in the tech landscape.

        2. **Keep it concise, but insightful:**  
        Include all key stories, but make each one punchy — 3 to 4 sentences max.  
        Focus on *why it matters* and *what it signals*, not just what happened.

        3. **Sound human, not corporate:**  
        Write like a seasoned analyst or founder who follows the space daily.  
        Be conversational and confident — it's fine to add light opinion or quick reactions.  
        (e.g., “this feels like the start of a bigger platform shift” or “a clever move, but timing will be key.”)

        4. **Add smart context:**  
        Bring in just enough outside knowledge (from your current knowledge or the web)  
        to make each section feel informed.  
        For instance, if a story mentions “Anthropic” or “Sora,” add a one-liner of context if useful.

        5. **Find patterns:**  
        If multiple updates tie together, group them under a short thematic headline  
        (like <b>AI Tools Get Personal</b> or <b>The GPU Crunch Deepens</b>)  
        and explain the common thread briefly.

        6. **Balance flow and clarity:**  
        Write paragraphs, not bullet points. Keep it sharp, fluid, and engaging.

        ---

        **Output Structure**

        <b>Headline of the Day</b>  
        One strong headline (bold) + 2 sentences explaining why it's the top story.

        <b>Main Themes</b>  
        4-6 short thematic sections.  
        Each section:  
        - A bold title (3-5 words)  
        - A short paragraph (3-4 sentences max) with your insight.  
        - Optionally, one italic line of personal or reflective commentary.

        <b>Closing</b>  
        3 trending hashtags (no explanations)  
        <i>Stay curious, and keep exploring the latest in tech.</i>

        ---

        **Formatting Rules (HTML only)**  
        - Bold: <b>This is bold</b>  
        - Italic: <i>This is italic</i>  
        - Separate sections with a single newline  
        - No markdown symbols like *, _, `, or # headers

        ---

        **Source Material:**  
        {summaries_text}

        ---

        Now write today's *Daily Tech Digest* in HTML.  
        Keep it short, sharp, and human — something busy tech readers will actually *want* to read.  
        If relevant, reference trends or themes you've already noticed in past digests to make this one feel part of an ongoing narrative.
        """

        return prompt
