import asyncio
import html
import re
from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import TelegramError, Forbidden
from src.config import Config, logger
from src.database.db import Database
from typing import Dict, Any
from datetime import datetime


class TelegramService:
    """
    Handles formatting and sending messages to all active Telegram subscribers.
    """

    def __init__(self):
        self.token = Config.TELEGRAM_BOT_TOKEN
        self.db = Database()  # Initialize database connection

        if not self.token:
            logger.warning("TELEGRAM_BOT_TOKEN not set. TelegramService is disabled.")
            self.bot = None
        else:
            self.bot = Bot(token=self.token)

    def _escape(self, text: str) -> str:
        """Escape HTML special characters for Telegram."""
        return html.escape(text or "")

    def _format_bullet_list(self, items: list) -> str:
        """Format a list of items as Telegram-safe bullet points."""
        if not items:
            return ""
        lines = []
        for item in items:
            clean_item = (item or "").replace("\n", " ").strip()
            formatted_item = re.sub(
                r"\*\*(.*?)\*\*", r"<b>\1</b>", self._escape(clean_item), count=1
            )
            lines.append(f"• {formatted_item}")
        return "\n".join(lines)

    def _format_datetime(self, dt_val):
        """
        Formats a datetime object or string to 'YYYY-MM-DD HH:MM' (local time).
        """
        if not dt_val:
            return "N/A"
        if isinstance(dt_val, datetime):
            return dt_val.strftime("%Y-%m-%d %H:%M")
        # Try parsing string
        try:
            parsed = datetime.fromisoformat(str(dt_val))
            return parsed.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return str(dt_val)

    def _format_message(self, job_data: Dict[str, Any]) -> str:
        """
        Formats the completed job data into a nice HTML message.
        """
        try:
            username = self._escape(job_data.get("channel_username", "N/A"))
            url = job_data.get("source_url", "#")
            summary = job_data.get("structured_summary", {})

            core_summary = self._escape(
                summary.get("core_summary", "No summary available.")
            )
            broader_impact = self._escape(summary.get("broader_impact", ""))

            insights = summary.get("technical_insights", [])
            dev_points = summary.get("developer_perspective", [])

            insights_text = self._format_bullet_list(insights)
            dev_points_text = self._format_bullet_list(dev_points)

            # Additional fields
            priority = self._escape(str(job_data.get("priority", "")))
            added_at = self._format_datetime(job_data.get("added_at", ""))
            processed_at = self._format_datetime(job_data.get("processed_at", ""))
            uploaded_at = self._format_datetime(job_data.get("upload_date", ""))
            likes = job_data.get("likes", 0)
            post_type = self._escape(job_data.get("post_type", "N/A"))
            video_duration = job_data.get("video_duration", None)
            if video_duration is not None:
                video_duration = f"{video_duration:.1f} sec"
            else:
                video_duration = "N/A"

            caption = self._escape(job_data.get("caption", ""))
            # Dynamic main title
            main_title = f"📢 <b>New {post_type.capitalize()} from @{username}</b>"

            message_parts = [
                main_title,
                "",
                f"<b>Caption:</b> {caption}" if caption else "",
                f"<b>Likes:</b> {likes}   <b>Priority:</b> {priority}",
                f"<b>Uploaded:</b> {uploaded_at}   <b>Added:</b> {added_at}   <b>Processed:</b> {processed_at}",
                f"<b>Duration:</b> {video_duration}",
                f"<b>Source:</b> <a href='{html.escape(url)}'>Instagram Post</a>",
                "",
                "<b>───────────────</b>",
                "<b>Core Summary</b>",
                core_summary,
            ]

            if insights_text:
                message_parts += [
                    "",
                    "<b>Technical Insights</b>",
                    insights_text,
                ]
            if dev_points_text:
                message_parts += [
                    "",
                    "<b>Developer Perspective</b>",
                    dev_points_text,
                ]
            if broader_impact:
                message_parts += [
                    "",
                    "<b>Broader Impact</b>",
                    broader_impact,
                ]

            hashtags = job_data.get("hashtags", [])
            # Remove empty lines at the end
            while message_parts and not message_parts[-1]:
                message_parts.pop()

            # Add hashtags at the end, if present
            if hashtags:
                hashtags_line = " ".join(self._escape(tag) for tag in hashtags)
                message_parts.append("")
                message_parts.append(hashtags_line)

            return "\n".join(message_parts)

        except Exception as e:
            logger.error(
                f"Error formatting Telegram message for job {job_data.get('_id')}: {e}"
            )
            return f"Error processing job {job_data.get('_id')}. See logs."

    async def _send_message_async(self, message: str, chat_id: int):
        """Async helper to send the message to a single chat and handle errors."""
        try:
            await self.bot.send_message(
                chat_id=chat_id,
                text=message,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Forbidden:
            # This is key for scalability: if a user blocks the bot, we deactivate them.
            logger.warning(f"Bot was blocked by user {chat_id}. Deactivating.")
            self.db.set_telegram_user_active_status(chat_id, is_active=False)
        except TelegramError as e:
            if "message is too long" in str(e):
                logger.warning(f"Message for {chat_id} is too long. Truncating.")
                truncated_msg = message[:4000] + "\n\n... (message truncated)"
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=truncated_msg,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            elif "Can't parse entities" in str(e):
                logger.error(
                    f"Telegram entity parse error for {chat_id}: {e}. Sending plain."
                )
                # Fallback: send as plain text (no HTML)
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=html.unescape(message),
                    disable_web_page_preview=True,
                )
            else:
                logger.error(f"Telegram send error for {chat_id}: {e}")

    def send_pipeline_completion_message(self, job_data: Dict[str, Any]):
        """
        Public, synchronous method to broadcast the notification to all active subscribers.
        """
        if not self.bot:
            return  # Service is disabled

        # 1. Fetch all active users from the database
        chat_ids = self.db.get_all_active_chat_ids()
        if not chat_ids:
            logger.info("No active Telegram subscribers to notify.")
            return

        logger.info(
            f"Formatting message for job {job_data.get('_id')} to be sent to {len(chat_ids)} users..."
        )
        message = self._format_message(job_data)

        async def broadcast():
            tasks = [self._send_message_async(message, chat_id) for chat_id in chat_ids]
            # Use gather to run all sending tasks concurrently
            await asyncio.gather(*tasks)

        try:
            asyncio.run(broadcast())
            logger.info(
                f"✅ Finished broadcasting Telegram notification for job {job_data.get('_id')}"
            )
        except Exception as e:
            logger.error(f"Failed to run Telegram broadcast: {e}")
