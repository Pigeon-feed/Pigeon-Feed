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

    # --- HELPER FUNCTIONS (No changes needed here) ---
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

    def send_pipeline_completion_message(self, job_data: Dict[str, Any]):
        """
        Public, synchronous method to broadcast the notification to all active subscribers.
        """
        if not self.token:
            return
        chat_ids = self.db.get_all_active_chat_ids()
        if not chat_ids:
            logger.info("No active Telegram subscribers to notify.")
            return

        logger.info(
            f"Broadcasting message for job {job_data.get('_id')} to {len(chat_ids)} users..."
        )

        bot = Bot(token=self.token)

        async def broadcast():
            tasks = [
                self._send_message_async(bot, job_data, chat_id) for chat_id in chat_ids
            ]
            await asyncio.gather(*tasks)

        try:
            asyncio.run(broadcast())
            logger.info(
                f"✅ Finished broadcasting Telegram notification for job {job_data.get('_id')}"
            )
        except Exception as e:
            logger.error(f"Failed to run Telegram broadcast: {e}")

    def send_login_failure_alert(self):
        """
        Sends a critical alert to all active subscribers that the Instagram
        login has failed and manual intervention is required.
        """
        if not self.token:
            logger.error("Cannot send alert because TELEGRAM_BOT_TOKEN is not set.")
            return
        
        chat_ids = self.db.get_all_active_chat_ids()
        if not chat_ids:
            logger.info("No active Telegram subscribers to send alert to.")
            return

        logger.info(f"Sending login failure alert to {len(chat_ids)} users...")
        
        bot = Bot(token=self.token)
        
        message_text = (
            "<b>🚨 CRITICAL ALERT: INSTAGRAM LOGIN FAILED 🚨</b>\n\n"
            "The Discoverer service could not log into Instagram.\n\n"
            "• The saved session is invalid or expired.\n"
            "• All fallback password login attempts failed (due to challenges, blocks, or bad passwords).\n\n"
            "<b>ACTION REQUIRED:</b> The service will be stopped until you manually create a new session file."
        )

        async def _send_alert(chat_id: int):
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=message_text,
                    parse_mode=ParseMode.HTML,
                )
            except Forbidden:
                logger.warning(f"Bot was blocked by user {chat_id}. Deactivating.")
                self.db.set_telegram_user_active_status(chat_id, is_active=False)
            except TelegramError as e:
                logger.error(f"Failed to send alert to chat {chat_id}: {e}")

        async def broadcast():
            tasks = [_send_alert(chat_id) for chat_id in chat_ids]
            await asyncio.gather(*tasks)

        try:
            asyncio.run(broadcast())
            logger.info("✅ Login failure alert broadcast complete.")
        except Exception as e:
            logger.error(f"Failed to run Telegram alert broadcast: {e}")
            
    def send_session_failure_alert(self):
        """
        Sends an alert to all active subscribers that the Instagram session
        has failed and a new session file needs to be created.
        """
        if not self.token:
            logger.error("Cannot send alert because TELEGRAM_BOT_TOKEN is not set.")
            return
        
        chat_ids = self.db.get_all_active_chat_ids()
        if not chat_ids:
            logger.info("No active Telegram subscribers to send alert to.")
            return

        logger.info(f"Sending session failure alert to {len(chat_ids)} users...")
        
        bot = Bot(token=self.token)
        
        message_text = (
            "<b>⚠️ ALERT: INSTAGRAM SESSION FAILURE ⚠️</b>\n\n"
            "The Discoverer service detected that the Instagram session is invalid or expired.\n\n"
            "• The existing session file could not be validated.\n"
            "• A new session file needs to be created using the Firefox login method.\n\n"
            "<b>ACTION REQUIRED:</b> Please create a new session file to restore service functionality."
        )

        async def _send_alert(chat_id: int):
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=message_text,
                    parse_mode=ParseMode.HTML,
                )
            except Forbidden:
                logger.warning(f"Bot was blocked by user {chat_id}. Deactivating.")
                self.db.set_telegram_user_active_status(chat_id, is_active=False)
            except TelegramError as e:
                logger.error(f"Failed to send alert to chat {chat_id}: {e}")

        async def broadcast():
            tasks = [_send_alert(chat_id) for chat_id in chat_ids]
            await asyncio.gather(*tasks)

        try:
            asyncio.run(broadcast())
            logger.info("✅ Session failure alert broadcast complete.")
        except Exception as e:
            logger.error(f"Failed to run Telegram alert broadcast: {e}")    