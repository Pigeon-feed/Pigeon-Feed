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
    def __init__(self):
        self.token = Config.TELEGRAM_BOT_TOKEN
        self.db = Database()
        if not self.token:
            logger.warning("TELEGRAM_BOT_TOKEN not set. TelegramService is disabled.")
            self.bot = None
        else:
            self.bot = Bot(token=self.token)

    # HELPER FUNCTIONS
    def _escape(self, text: str) -> str:
        return html.escape(str(text or ""))

    def _format_bullet_list(self, items: list) -> str:
        if not items: return ""
        lines = [f"• {re.sub(r'\\*\\*(.*?)\\*\\*', r'<b>\\1</b>', self._escape(item.replace('\\n', ' ').strip()), count=1)}" for item in items]
        return "\n".join(lines)

    def _format_datetime(self, dt_val):
        if not dt_val: return "N/A"
        dt = dt_val if isinstance(dt_val, datetime) else datetime.fromisoformat(str(dt_val))
        return dt.strftime("%Y-%m-%d %H:%M")


    def _format_primary_message(self, job_data: Dict[str, Any]) -> str:
        """Formats the main, high-level summary message."""
        username = self._escape(job_data.get("channel_username", "N/A"))
        url = job_data.get("source_url", "#")
        summary = job_data.get("structured_summary", {})
        core_summary = self._escape(summary.get("core_summary", "No summary available."))
        post_type = self._escape(job_data.get("post_type", "N/A"))
        
        main_title = f"📢 <b>New {post_type.capitalize()} from @{username}</b>"

        message_parts = [
            main_title,
            "",
            "<b>Core Summary</b>",
            core_summary,
            "",
            "<b>───────────────</b>",
            f"<b>Likes:</b> {job_data.get('likes', 0)}",
            f"<b>Priority:</b> {self._escape(str(job_data.get('priority', '')))}",
            f"<b>Source:</b> <a href='{html.escape(url)}'>View on Instagram</a>",
        ]
        return "\n".join(filter(None, message_parts))

    def _format_details_message(self, job_data: Dict[str, Any]) -> str:
        """Formats the detailed, secondary message sent as a reply."""
        summary = job_data.get("structured_summary", {})
        insights = summary.get("technical_insights", [])
        dev_points = summary.get("developer_perspective", [])
        broader_impact = self._escape(summary.get("broader_impact", ""))

        insights_text = self._format_bullet_list(insights)
        dev_points_text = self._format_bullet_list(dev_points)

        message_parts = []

        if insights_text:
            message_parts.extend(["<b>Technical Insights</b>", insights_text, ""])
        if dev_points_text:
            message_parts.extend(["<b>Developer Perspective</b>", dev_points_text, ""])
        if broader_impact:
            message_parts.extend(["<b>Broader Impact</b>", broader_impact])

        return "\n".join(filter(None, message_parts)).strip()

    def _format_full_message(self, job_data: Dict[str, Any]) -> str:
        """Combines primary and details into one for the initial send attempt."""
        primary = self._format_primary_message(job_data)
        details = self._format_details_message(job_data)
        return f"{primary}\n\n{details}"

    # --- NEW: REBUILT SENDING LOGIC ---

    async def _send_message_async(self, job_data: Dict[str, Any], chat_id: int):
        """
        Async helper to send a message, with automatic splitting for long messages.
        """
        full_message = self._format_full_message(job_data)

        try:
            # --- Attempt 1: Send everything in a single message ---
            await self.bot.send_message(
                chat_id=chat_id,
                text=full_message,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Forbidden:
            logger.warning(f"Bot was blocked by user {chat_id}. Deactivating.")
            self.db.set_telegram_user_active_status(chat_id, is_active=False)
        except TelegramError as e:
            if "message is too long" in str(e):
                # --- Attempt 2: The message is too long, so split it ---
                logger.warning(f"Message for {chat_id} is too long. Splitting into a thread.")
                try:
                    # Send the primary "teaser" message first and get its ID
                    primary_msg = self._format_primary_message(job_data)
                    sent_message = await self.bot.send_message(
                        chat_id=chat_id,
                        text=primary_msg,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                    
                    # Send the detailed message as a REPLY to the first message
                    details_msg = self._format_details_message(job_data)
                    # Safety truncation for the details message, just in case
                    if len(details_msg) > 4096:
                         details_msg = details_msg[:4090] + "..."
                    
                    if details_msg: # Only send details if there are any
                        await self.bot.send_message(
                            chat_id=chat_id,
                            text=details_msg,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                            reply_to_message_id=sent_message.message_id
                        )

                except Exception as split_e:
                    logger.error(f"Failed to send split message to {chat_id}: {split_e}")

            elif "Can't parse entities" in str(e):
                # Fallback for bad HTML formatting
                logger.error(f"Telegram entity parse error for {chat_id}: {e}. Sending plain.")
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=html.unescape(full_message[:4090]),
                    disable_web_page_preview=True,
                )
            else:
                logger.error(f"Telegram send error for {chat_id}: {e}")

    def send_pipeline_completion_message(self, job_data: Dict[str, Any]):
        """
        Public, synchronous method to broadcast the notification to all active subscribers.
        """
        if not self.bot:
            return

        chat_ids = self.db.get_all_active_chat_ids()
        if not chat_ids:
            logger.info("No active Telegram subscribers to notify.")
            return

        logger.info(f"Broadcasting message for job {job_data.get('_id')} to {len(chat_ids)} users...")
        
        async def broadcast():
            # Pass the full job_data to the async sender, which now handles all formatting
            tasks = [self._send_message_async(job_data, chat_id) for chat_id in chat_ids]
            await asyncio.gather(*tasks)

        try:
            asyncio.run(broadcast())
            logger.info(f"✅ Finished broadcasting Telegram notification for job {job_data.get('_id')}")
        except Exception as e:
            logger.error(f"Failed to run Telegram broadcast: {e}")