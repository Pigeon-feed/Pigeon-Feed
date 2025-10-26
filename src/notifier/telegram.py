import asyncio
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

    def _format_message(self, job_data: Dict[str, Any]) -> str:
        """
        Formats the completed job data into a nice HTML message.
        This is the "InstagramContentFormatter" logic you mentioned.
        """
        try:
            username = job_data.get('channel_username', 'N/A')
            url = job_data.get('source_url', '#')
            summary = job_data.get('structured_summary', {})
            
            # Get the core data
            core_summary = summary.get('core_summary', 'No summary available.')
            broader_impact = summary.get('broader_impact', '')
            
            # Get lists of insights
            insights = summary.get('technical_insights', [])
            dev_points = summary.get('developer_perspective', [])
            
            # Format lists into HTML, cleaning up the parsed strings
            def format_list(items: list) -> str:
                html = ""
                for item in items:
                    clean_item = item.replace("\n", " ").strip()
                    formatted_item = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', clean_item, count=1)

                    html += f"<li>{formatted_item}</li>"
                return html

            insights_html = format_list(insights)
            dev_points_html = format_list(dev_points)

            # Build the final message
            message = (
                f"<b>✅ New Content Processed!</b>\n\n"
                f"<b>Channel:</b> @{username}\n"
                f"<b>Source:</b> <a href='{url}'>Original Post</a>\n\n"
                f"<b><u>Core Summary</u></b>\n"
                f"{core_summary}\n\n"
            )

            if insights_html:
                message += (
                    f"<b><u>Technical Insights</u></b>\n"
                    f"<ul>{insights_html}</ul>\n"
                )
            
            if dev_points_html:
                message += (
                    f"<b><u>Developer Perspective</u></b>\n"
                    f"<ul>{dev_points_html}</ul>\n"
                )

            if broader_impact:
                message += (
                    f"<b><u>Broader Impact</u></b>\n"
                    f"{broader_impact}\n"
                )

            return message
        
        except Exception as e:
            logger.error(f"Error formatting Telegram message for job {job_data.get('_id')}: {e}")
            return f"Error processing job {job_data.get('_id')}. See logs."

    async def _send_message_async(self, message: str):
        """Async helper to send the message."""
        try:
            await self.bot.send_message(
                chat_id=self.chat_id,
                text=message,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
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
                    disable_web_page_preview=True
                )
            else:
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
            # Use asyncio.run() to bridge the sync worker and async library
            asyncio.run(self._send_message_async(message))
            logger.info(f"Sent Telegram notification for job {job_data.get('_id')}")
        except Exception as e:
            logger.error(f"Failed to send Telegram message: {e}")