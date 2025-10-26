import asyncio
import html
import re
from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import TelegramError
from src.config import Config, logger
from typing import Dict, Any


class TelegramService:
    """
    Handles formatting and sending messages to Telegram.
    """

    def __init__(self):
        self.token = Config.TELEGRAM_BOT_TOKEN
        self.chat_id = Config.TELEGRAM_CHAT_ID

        if not self.token:
            logger.warning("TELEGRAM_BOT_TOKEN not set. TelegramService is disabled.")
            self.bot = None
        elif not self.chat_id:
            logger.error("TELEGRAM_CHAT_ID not set. TelegramService is disabled.")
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
            # Bold the first **...** if present
            formatted_item = re.sub(
                r"\*\*(.*?)\*\*", r"<b>\1</b>", self._escape(clean_item), count=1
            )
            lines.append(f"• {formatted_item}")
        return "\n".join(lines)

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
            caption = self._escape(job_data.get("caption", ""))
            likes = job_data.get("likes", 0)
            post_type = self._escape(job_data.get("post_type", "N/A"))
            video_duration = job_data.get("video_duration", None)
            if video_duration is not None:
                video_duration = f"{video_duration:.1f} sec"
            else:
                video_duration = "N/A"

            message_parts = [
                "<b>✅ New Instagram Content Processed!</b>",
                "",
                f"<b>Channel:</b> @{username}",
                f"<b>Type:</b> {post_type}",
                f"<b>Likes:</b> {likes}",
                f"<b>Duration:</b> {video_duration}",
                f"<b>Source:</b> <a href='{html.escape(url)}'>Original Post</a>",
            ]

            if caption:
                message_parts += [
                    "",
                    "<b><u>Caption</u></b>",
                    caption,
                ]

            message_parts += [
                "",
                "<b><u>Core Summary</u></b>",
                core_summary,
            ]

            if insights_text:
                message_parts += [
                    "",
                    "<b><u>Technical Insights</u></b>",
                    insights_text,
                ]
            if dev_points_text:
                message_parts += [
                    "",
                    "<b><u>Developer Perspective</u></b>",
                    dev_points_text,
                ]
            if broader_impact:
                message_parts += [
                    "",
                    "<b><u>Broader Impact</u></b>",
                    broader_impact,
                ]

            # Remove empty lines at the end
            while message_parts and not message_parts[-1]:
                message_parts.pop()

            return "\n".join(message_parts)

        except Exception as e:
            logger.error(
                f"Error formatting Telegram message for job {job_data.get('_id')}: {e}"
            )
            return f"Error processing job {job_data.get('_id')}. See logs."

    async def _send_message_async(self, message: str):
        """Async helper to send the message."""
        try:
            await self.bot.send_message(
                chat_id=self.chat_id,
                text=message,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except TelegramError as e:
            # Handle messages that are too long
            if "message is too long" in str(e):
                logger.warning("Message too long. Sending truncated version.")
                truncated_msg = message[:4000] + "\n\n... (message truncated)"
                await self.bot.send_message(
                    chat_id=self.chat_id,
                    text=truncated_msg,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            elif "Can't parse entities" in str(e):
                logger.error(
                    f"Telegram entity parse error: {e}. Attempting to send as plain text."
                )
                # Fallback: send as plain text (no HTML)
                await self.bot.send_message(
                    chat_id=self.chat_id,
                    text=html.unescape(message),
                    parse_mode=None,
                    disable_web_page_preview=True,
                )
            else:
                logger.error(f"Telegram send error: {e}")
                raise e

    def send_pipeline_completion_message(self, job_data: Dict[str, Any]):
        """
        Public, synchronous method to send the notification.
        This hides the async logic from the worker.
        """
        if not self.bot:
            return  # Service is disabled

        logger.info(f"Formatting Telegram message for job {job_data.get('_id')}...")
        message = self._format_message(job_data)

        try:
            asyncio.run(self._send_message_async(message))
            logger.info(f"Sent Telegram notification for job {job_data.get('_id')}")
        except Exception as e:
            logger.error(f"Failed to send Telegram message: {e}")
