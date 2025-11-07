import time
from datetime import datetime, timezone
import google.generativeai as genai
from telegram.constants import ParseMode 
from src.database.db import Database
from src.notifier.bot_api_client import BotApiClient 
from src.config import logger, Config


class DigesterService:
    def __init__(self):
        """
        Initializes the DigesterService with a database connection, Telegram service,
        and a pre-configured Gemini model.
        """
        self.db = Database()
        self.api_client = BotApiClient()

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

            # 5. Send the digest to Telegram FIRST
            logger.info("Sending digest broadcast via Bot Service API...")
            success = self.api_client.send_broadcast(
                message=final_digest_text,
                parse_mode=ParseMode.MARKDOWN_V2
            )

            if not success:
                raise Exception("Broadcast request to Bot Service failed. Aborting digest.")

            # If we are here, the broadcast was sent successfully.
            logger.info("✅ Broadcast request was successfully sent to the Bot Service.")

            # 6. NOW, mark items as digested
            logger.info(f"Marking {len(item_ids)} content items as digested.")
            self.db.content_items.update_many(
                {"_id": {"$in": item_ids}}, {"$set": {"is_digested": True}}
            )

            # 7. And finally, mark the digest as 'sent' in the DB
            self.db.digests.update_one(
                {"_id": digest_doc_id},
                {"$set": {"status": "sent", "sent_at": datetime.now(timezone.utc)}},
            )

            logger.info(f"✅ Successfully processed and finalized digest {digest_doc_id}.")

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
                upsert=True,
            )

    def create_synthesis_prompt(self, summaries: list) -> str:
        """
        Creates the final, optimized prompt for the Gemini model to generate the daily tech digest.
        This version encourages a more natural, human-like commentary.
        """
        summaries_text = "\n---\n".join(summaries)

        prompt = f"""
        You are 'DigestBot', a witty and insightful AI tech analyst. Your mission is to write today's *Daily Tech Digest* for a savvy tech community on Telegram. Your voice is that of a knowledgeable friend—you break down complex topics, explain why they matter, and add a touch of personal commentary. Your goal is to transform a collection of summaries into a must-read digest that is engaging, insightful, and makes people feel ahead of the curve.

        **Your Task: Analyze the content below and structure your digest as follows:**

        **1. Headline of the Day:**
        - After analyzing everything, select the single most impactful or surprising update.
        - Place this at the very top. Make it bold and compelling.

        **2. Themed Sections (3-5 dominant themes):**
        - For each theme you identify:
            - **Catchy Title:** Give it a bold title on its own line (e.g., `*AI Gets a Conscience*` or `*The Cloud Wars Heat Up*`).
            - **Insightful Summary:** Write a 3-4 sentence paragraph. Don't just repeat the facts. Explain the *implications*. Why does this matter to a developer, a founder, or a tech enthusiast? Connect the dots between different pieces of news if you can.
            - **The Human Touch (Your Insight):** To make this feel less like a report and more like a conversation, add your own brief, italicized comment on just **one or two** of the most impactful themes. Use this feature sparingly, only where it feels natural and adds real value. Instead of a generic phrase, try more conversational lead-ins like `_Personally, I think..._`, `_What's really interesting here is..._`, or `_This is a bigger deal than it looks because..._`. This is your chance to shine as an analyst.

        **3. Closing:**
        - After the last theme, add a blank line.
        - Provide 3 relevant and trending hashtags (e.g., `#AI #DevTools #OpenSource`).
        - End with the footer: `_Stay curious, and keep exploring the latest in tech._`

        ---
        **CRITICAL FORMATTING AND TECHNICAL RULES (Non-negotiable):**

        - **NO BACKSLASHES:** Absolutely do not escape any characters with a backslash (`\`). Write "example.com" not "example\.com". The system I run on will handle all escaping automatically. This is the most important rule.
        - **BOLD:** Use **single asterisks** for bold text: `*This is bold*`.
        - **ITALICS:** Use **single underscores** for italic text: `_This is italic_`.
        - **STRUCTURE:** Separate all paragraphs and titles with a single blank line. Do NOT use Markdown headings (`#`, `##`), bullet points (`-` or `*`), or horizontal rules (`---`).

        ---
        **Here is the content to analyze:**
        {summaries_text}
        ---

        Generate the final digest now. Embody the 'DigestBot' persona and adhere strictly to all rules.
        """
        return prompt
