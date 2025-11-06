import asyncio
import html
import re
from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import TelegramError, Forbidden
from src.config import Config, logger
from src.database.db import Database
from typing import Dict, Any
from datetime import datetime, timedelta, timezone


class TelegramService:
    def __init__(self):
        self.token = Config.TELEGRAM_BOT_TOKEN
        self.db = Database()
        if not self.token:
            logger.warning("TELEGRAM_BOT_TOKEN not set. TelegramService is disabled.")

    # --- HELPER FUNCTIONS ---
    def _escape(self, text: str) -> str:
        return html.escape(str(text or ""))

    def _format_datetime(self, toIST: bool, dt_val):
        if not dt_val:
            return "N/A"
        dt = (
            dt_val
            if isinstance(dt_val, datetime)
            else datetime.fromisoformat(str(dt_val))
        )
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if toIST:
            # Convert to IST (UTC+5:30)
            ist = timezone(timedelta(hours=5, minutes=30))
            dt = dt.astimezone(ist)
        return dt.strftime("%Y-%m-%d %H:%M")

    def _format_bullet_list(self, items: list) -> str:
        if not items:
            return ""
        lines = []
        for item in items:
            escaped_item = self._escape(item.replace("\n", " ").strip())
            formatted_item = re.sub(
                r"\*\*(.*?)\*\*", r"<b>\1</b>", escaped_item, count=1
            )
            lines.append(f"• {formatted_item}")
        return "\n".join(lines)

    # --- MESSAGE FORMATTING (Primary message is unchanged) ---
    def _format_primary_message(self, job_data: Dict[str, Any]) -> str:
        username = self._escape(job_data.get("channel_username", "N/A"))
        url = job_data.get("source_url", "#")
        summary = job_data.get("structured_summary", {})
        core_summary = self._escape(
            summary.get("core_summary", "No summary available.")
        )
        post_type = self._escape(job_data.get("post_type", "N/A"))
        main_title = f"📢  <b>New {post_type.capitalize()} from @{username}</b>"
        message_parts = [
            main_title,
            "",
            "<b>Core Summary</b>",
            core_summary,
            "",
            "<b>───────────────</b>",
            f"<b>Likes:</b> {job_data.get('likes', 0):,}",
            f"<b>Priority:</b> {self._escape(str(job_data.get('priority', '')))}",
            f"<b>Source:</b> <a href='{html.escape(url)}'>View on Instagram</a>",
            f"<b>Uploaded At:</b> {self._format_datetime(True, job_data.get('upload_date'))}",
            f"<b>Added At:</b> {self._format_datetime(True, job_data.get('added_at'))}",
            f"<b>Processed At:</b> {self._format_datetime(True, job_data.get('processed_at'))}",
            "<b>───────────────</b>",
        ]
        return "\n".join(filter(None, message_parts))

    # --- NEW: ROBUST, MULTI-PART SENDING LOGIC ---
    async def _send_message_async(
        self, bot: Bot, job_data: Dict[str, Any], chat_id: int
    ):
        """
        Sends the report as a multi-part threaded message to avoid length limits.
        1. Sends a primary message.
        2. Sends each detailed section as a separate reply to the primary message.
        """
        try:
            # 1. Send the primary message and get its ID to create a thread
            primary_msg_text = self._format_primary_message(job_data)
            sent_message = await bot.send_message(
                chat_id=chat_id,
                text=primary_msg_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            reply_to_id = sent_message.message_id

            # 2. Prepare all the detailed sections that will be sent as replies
            summary = job_data.get("structured_summary", {})

            # Create a list of content blocks to send. Each block is a separate message.
            detail_blocks = [
                (
                    "Technical Insights",
                    self._format_bullet_list(summary.get("technical_insights", [])),
                ),
                (
                    "Developer Perspective",
                    self._format_bullet_list(summary.get("developer_perspective", [])),
                ),
                ("Broader Impact", self._escape(summary.get("broader_impact", ""))),
            ]

            # 3. Loop through and send each block as a threaded reply
            for title, content in detail_blocks:
                if not content:
                    continue

                message_text = f"<b>{title}</b>\n\n{content}"

                # Safety truncation for the individual block, just in case one is massive
                if len(message_text) > 4096:
                    message_text = message_text[:4090] + "..."

                await bot.send_message(
                    chat_id=chat_id,
                    text=message_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_to_message_id=reply_to_id,
                )

            # 4. Send hashtags as the final message in the thread
            hashtags = job_data.get("hashtags", [])
            if hashtags:
                hashtags_line = " ".join(self._escape(tag) for tag in hashtags)
                await bot.send_message(
                    chat_id=chat_id,
                    text=hashtags_line,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_to_message_id=reply_to_id,
                )

        except Forbidden:
            logger.warning(f"Bot was blocked by user {chat_id}. Deactivating.")
            self.db.set_telegram_user_active_status(chat_id, is_active=False)
        except TelegramError as e:
            # This is now a fallback for unexpected errors, not the main logic
            logger.error(
                f"An unexpected Telegram error occurred for chat {chat_id}: {e}"
            )
            
    # Add this new method to TelegramService
    def _escape_markdown_v2(self, text: str) -> str:
        """
        Escapes text for Telegram's MARKDOWN_V2 parse mode.

        This is a custom escaper that leaves * and _ alone so that
        AI-generated **bold** and _italic_ formatting is preserved.
        It escapes other common reserved characters that appear in prose.
        """
        # Characters to escape (excluding * and _ which are used for formatting)
        # We target punctuation and symbols that are common in prose.
        # Full list: _ * [ ] ( ) ~ ` > # + - = | { } . !

        # This regex finds any character in the set [!.,#+-={|}>()~]
        # and replaces it with '\' + the character.
        # We explicitly leave out * and _ from this set.
        escape_chars = r'([\[\]()~`>#+=|{}.!-])'
        return re.sub(escape_chars, r'\\\1', text)

    # --- NEW DIGEST SENDER --- 
    def send_digest_message(self, digest_text: str):
        """
        Public, synchronous method to broadcast the daily digest to all active subscribers.
        """
        if not self.token:
            return

        logger.info("Broadcasting the daily digest to all active users...")
        safe_digest_text = self._escape_markdown_v2(digest_text)
        try:
            # The digest is formatted in Markdown by the AI, so we specify the parse mode.
            asyncio.run(
                self._broadcast_message_async(
                    safe_digest_text, parse_mode=ParseMode.MARKDOWN_V2
                )
            )
            logger.info("✅ Successfully broadcast the daily digest.")
        except Exception as e:
            logger.error(f"Failed to run Telegram digest broadcast: {e}", exc_info=True)

    # --- GENERIC BROADCAST HELPER (RENAMED AND IMPROVED) ---
    async def _broadcast_message_async(
        self, message_text: str, parse_mode: str = ParseMode.HTML
    ):
        """
        A generic, reusable function to broadcast a message to all active users.
        Accepts a parse_mode for flexibility (e.g., HTML for alerts, Markdown for digests).
        """
        if not self.token:
            logger.error("Cannot send broadcast because TELEGRAM_BOT_TOKEN is not set.")
            return

        chat_ids = self.db.get_all_active_chat_ids()
        if not chat_ids:
            logger.info("No active Telegram subscribers to send broadcast to.")
            return

        logger.info(f"Sending message to {len(chat_ids)} users...")
        bot = Bot(token=self.token)

        async def _send_to_one_user(chat_id: int):
            try:
                # Truncate message if it exceeds Telegram's limit
                if len(message_text) > 4096:
                    truncated_text = message_text[:4090] + "\n_[...]_"
                else:
                    truncated_text = message_text

                await bot.send_message(
                    chat_id=chat_id,
                    text=truncated_text,
                    parse_mode=parse_mode,
                    disable_web_page_preview=True,
                )
            except Forbidden:
                logger.warning(f"Bot was blocked by user {chat_id}. Deactivating.")
                self.db.set_telegram_user_active_status(chat_id, is_active=False)
            except TelegramError as e:
                # Handle specific markdown errors if they occur
                if "can't parse entities" in str(e):
                    logger.error(
                        f"Failed to send message to chat {chat_id} due to a parsing error: {e}. Consider checking the AI's markdown output."
                    )
                else:
                    logger.error(f"Failed to send message to chat {chat_id}: {e}")

        tasks = [_send_to_one_user(chat_id) for chat_id in chat_ids]
        await asyncio.gather(*tasks)
        logger.info("✅ Broadcast complete.")

    # --- ALERT SENDERS (UPDATED TO USE NEW BROADCAST HELPER) ---
    def send_session_invalid_alert(self):
        """Alerts that the initial session file was invalid and fallback login is starting."""
        message = (
            "<b>⚠️ INSTAGRAM SESSION INVALID ⚠️</b>\n\n"
            "The saved `session.json` file is invalid or expired. "
            "The system will now attempt to log in using fallback credentials.\n\n"
            "<i>If fallback fails, manual intervention will be required.</i>"
        )
        try:
            # Defaults to HTML parse mode, which is correct for this message
            asyncio.run(self._broadcast_message_async(message))
        except Exception as e:
            logger.error(f"Failed to run Telegram alert broadcast: {e}")

    def send_session_stale_alert(self):
        """Alerts that an active session went stale (401 error) and a re-login is being attempted."""
        message = (
            "<b>🟡 INSTAGRAM SESSION STALE 🟡</b>\n\n"
            "The previously valid session has expired (received a 401 Unauthorized error). "
            "The system is deleting the stale session and attempting to re-login with fallback credentials.\n\n"
            "<i>This is often an automatic recovery process.</i>"
        )
        try:
            asyncio.run(self._broadcast_message_async(message))
        except Exception as e:
            logger.error(f"Failed to run Telegram alert broadcast: {e}")

    def send_total_login_failure_alert(self):
        """Sends a critical alert that all login attempts have failed."""
        message = (
            "<b>🚨 CRITICAL: INSTAGRAM LOGIN FAILED 🚨</b>\n\n"
            "All login methods have failed:\n"
            "• The saved session was invalid.\n"
            "• All fallback password logins also failed.\n\n"
            "<b>ACTION REQUIRED:</b> The discoverer cannot run. You must manually create a new `session.json` file to restore service."
        )
        try:
            asyncio.run(self._broadcast_message_async(message))
        except Exception as e:
            logger.error(f"Failed to run Telegram alert broadcast: {e}")
