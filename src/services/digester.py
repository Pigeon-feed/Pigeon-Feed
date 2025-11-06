import time
from datetime import datetime, timezone
import google.generativeai as genai
from src.database.db import Database
from src.notifier.telegram_service import TelegramService
from src.config import logger, Config


class DigesterService:
    def __init__(self):
        """
        Initializes the DigesterService with a database connection, Telegram service,
        and a pre-configured Gemini model.
        """
        self.db = Database()
        self.telegram_service = TelegramService()

        # Initialize the Gemini client directly
        try:
            api_key = Config.get_current_api_key()
            if not isinstance(api_key, str) or not api_key:
                raise ValueError("Google API Key must be a non-empty string.")

            genai.configure(api_key=api_key)
            # Using the model specified in your example
            self.model = genai.GenerativeModel("gemini-2.0-flash")
            logger.info(
                "✅ DigesterService initialized successfully with Gemini model."
            )

        except Exception as e:
            logger.error(
                f"❌ Failed to initialize Gemini model in DigesterService: {e}"
            )
            self.model = None

    def run_daily_digest(self):
        """
        Queries content from the last 24 hours, uses an AI model to synthesize
        a daily digest with key themes and a headline, and sends it.
        """
        if not self.model:
            logger.error(
                "Cannot run daily digest because Gemini model is not initialized."
            )
            return

        logger.info("🚀 Starting daily digest run...")
        digest_doc_id = (
            f"daily-digest-{int(time.time())}"  # Define here for error handling
        )

        try:
            # 1. Query for content from the last 24 hours using the new DB method
            items_to_digest = self.db.get_undigested_items_for_digest()

            if not items_to_digest:
                logger.info("No new items in the last 24 hours to digest. Exiting.")
                return

            logger.info(
                f"Found {len(items_to_digest)} new items to synthesize for the digest."
            )

            # 2. Collect summaries and insights for the AI model
            summaries_for_ai = []
            for item in items_to_digest:
                raw_summary = item.get("final_summary_report")
                if raw_summary:
                    summaries_for_ai.append(raw_summary)

            # 3. Send to Gemini to synthesize the digest
            digest_prompt = self.create_synthesis_prompt(summaries_for_ai)
            logger.info("Synthesizing digest content with AI model...")
            response = self.model.generate_content(digest_prompt)
            logger.info("Digest synthesis complete.")
            logger.info(f"Generated digest text: {response.text}")
            final_digest_text = response.text

            # 4. Create the digest record in the DB (status: generated)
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

            # 5. CRITICAL: Mark items as digested *BEFORE* sending
            self.db.content_items.update_many(
                {"_id": {"$in": item_ids}}, {"$set": {"is_digested": True}}
            )

            # 6. Send the digest to Telegram
            self.telegram_service.send_digest_message(final_digest_text)

            # 7. Mark the digest as 'sent' in the DB
            self.db.digests.update_one(
                {"_id": digest_doc_id},
                {"$set": {"status": "sent", "sent_at": datetime.now(timezone.utc)}},
            )

            logger.info(f"✅ Successfully generated and sent digest {digest_doc_id}.")

        except Exception as e:
            logger.error(f"❌ Failed to run daily digest: {e}", exc_info=True)
            self.db.digests.update_one(
                {"_id": digest_doc_id},
                {
                    "$set": {
                        "status": "failed",
                        "error_message": str(e),
                        "created_at": datetime.now(
                            timezone.utc
                        ),  # Add created_at on upsert
                    },
                    "$setOnInsert": {
                        # Add any other fields you need on creation,
                        # though 'item_ids' might be empty if it failed early.
                        "content_item_ids": []
                    },
                },
                upsert=True,  # This is the key
            )

    def create_synthesis_prompt(self, summaries: list) -> str:
        """
        Creates the final prompt to be sent to the Gemini model for synthesis.
        This prompt is engineered to be insightful, engaging, and to spark curiosity.
        """
        summaries_text = "\n---\n".join(summaries)

        prompt = f"""
        You are an expert tech analyst writing today's **Daily Tech Digest** based on multiple posts and insights.

        Analyze the following content carefully. Your task is to:

        1. **Identify top dominant themes** of the day (major topics, trends, or discoveries).
        2. For each theme:
        - Give it a **title** (as a bold heading).
        - Write a **3-4 sentence summary** that captures the essence, importance, and implications.
        - Optionally, mention **notable companies, creators, or platforms** involved.
        3. **Select a “Headline of the Day”** — the single most impactful update. Make it bold and concise.
        4. **Add 3 trending hashtags** based on the topics covered (use real hashtags like #AI, #OpenSource, #TechTrends).
        5. Write in an engaging, reader-friendly tone — mix professionalism with curiosity. Avoid bullet points; use clean markdown sections.
        6. At the end, add a short footer like:
        "_Stay curious, and keep exploring the latest in tech._"

        Here is the content to analyze:
        ---
        {summaries_text}
        ---

        Generate the final digest in **Markdown** format now.
        """
        return prompt
