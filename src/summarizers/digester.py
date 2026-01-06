import time
import re
from datetime import datetime, timezone
import google.generativeai as genai
from google.ai.generativelanguage_v1beta.types import Content, Part
import html

from telegram.constants import ParseMode
from src.database.db import Database
from src.notifier.bot_api_client import BotApiClient
from src.config import logger, Config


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

            logger.info("Digester model initialized", extra={
                "service": "DigesterService",
                "model": "gemini-2.5-flash",
                "event_category": "initialization",
                "status": "success"
            })

            # Try to restore previous chat session context if available
            saved_history = self.db.get_digestbot_chat_history()
            if saved_history:
                history = deserialize_gemini_history(saved_history)
                self.chat_session = self.model.start_chat(history=history)
                logger.info("Digester chat history restored", extra={
                    "service": "DigesterService",
                    "event_category": "initialization",
                    "status": "success"
                })
            else:
                self.chat_session = self.model.start_chat(history=[])
                logger.info("Digester chat session started", extra={
                    "service": "DigesterService",
                    "event_category": "initialization",
                    "status": "fresh"
                })

        except Exception as e:
            logger.exception("DigesterService initialization failed", extra={
                "service": "DigesterService",
                "event_category": "initialization",
                "status": "failed"
            })

    def run_daily_digest(self):
        """
        Generates and sends the daily tech digest using a persistent Gemini chat session.
        """
        if not self.model or not self.chat_session:
            logger.error("Digester model or chat session not initialized", extra={
                "service": "DigesterService",
                "event_category": "processing",
                "status": "failed"
            })
            return

        start_time = time.time()
        logger.info("Daily digest run started", extra={
            "service": "DigesterService",
            "event_category": "processing",
            "pipeline_stage": "digest"
        })
        digest_doc_id = f"daily-digest-{int(time.time())}"

        try:
            # Step 1: Fetch undigested content
            items_to_digest = self.db.get_undigested_items_for_digest()

            if not items_to_digest:
                duration_ms = (time.time() - start_time) * 1000
                logger.info("No undigested items available", extra={
                    "service": "DigesterService",
                    "event_category": "processing",
                    "duration_ms": duration_ms,
                    "status": "no_content"
                })
                return

            logger.info("Items collected for digestion", extra={
                "service": "DigesterService",
                "item_count": len(items_to_digest),
                "event_category": "processing"
            })

            # Step 2: Prepare input for Gemini
            summaries_for_ai = [
                item.get("final_summary_report")
                for item in items_to_digest
                if item.get("final_summary_report")
            ]

            digest_prompt = self.create_synthesis_prompt(summaries_for_ai)

            # Step 3: Send to Gemini (persistent chat session)
            synthesis_start = time.time()
            logger.info("Digestion synthesis started", extra={
                "service": "DigesterService",
                "event_category": "processing",
                "pipeline_stage": "synthesis"
            })
            response = self.chat_session.send_message(digest_prompt)
            final_digest_text = response.text.strip()
            synthesis_ms = (time.time() - synthesis_start) * 1000
            logger.info("Digestion synthesis completed", extra={
                "service": "DigesterService",
                "event_category": "processing",
                "duration_ms": synthesis_ms,
                "status": "success"
            })

            # Step 4: Store chat history for persistence
            safe_history = serialize_gemini_history(self.chat_session.history)
            self.db.save_digestbot_chat_history(safe_history)
            logger.info("Digester chat history persisted", extra={
                "service": "DigesterService",
                "event_category": "storage"
            })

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

            logger.info("Digest record stored", extra={
                "service": "DigesterService",
                "digest_id": digest_doc_id,
                "item_count": len(item_ids),
                "event_category": "storage",
                "status": "success"
            })
            
            # Step 6: Send to Telegram
            success = self.api_client.send_broadcast(
                message=final_digest_text, parse_mode=ParseMode.HTML
            )

            if not success:
                raise Exception("Failed to send digest broadcast to Telegram API.")

            logger.info("Digest sent to Telegram", extra={
                "service": "DigesterService",
                "digest_id": digest_doc_id,
                "event_category": "notification",
                "status": "success"
            })

            # Step 7: Mark items as digested and update digest status
            self.db.content_items.update_many(
                {"_id": {"$in": item_ids}}, {"$set": {"is_digested": True}}
            )

            self.db.digests.update_one(
                {"_id": digest_doc_id},
                {"$set": {"status": "sent", "sent_at": datetime.now(timezone.utc)}},
            )

            logger.info("Digest finalized", extra={
                "service": "DigesterService",
                "digest_id": digest_doc_id,
                "item_count": len(item_ids),
                "event_category": "processing",
                "status": "success"
            })

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception("Daily digest generation failed", extra={
                "service": "DigesterService",
                "digest_id": digest_doc_id,
                "duration_ms": duration_ms,
                "event_category": "processing",
                "status": "failed"
            })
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
