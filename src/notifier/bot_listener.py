import sys
import os
from telegram import Update
from telegram.error import Forbidden
from telegram.ext import Application, CommandHandler, ContextTypes

# Import your database and schema
from src.database.db import Database
from src.database.schemas import TelegramUserSchema, ChannelSchema
from src.config import Config, logger


# --- Command Handlers (Your code, no changes) ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles the /start command, saves the user to the DB, and makes them active."""
    if not update.message or not update.message.from_user:
        return
    user_info = update.message.from_user
    chat_id = update.message.chat_id
    user = TelegramUserSchema(
        _id=chat_id,
        username=user_info.username,
        first_name=user_info.first_name,
        is_active=True,
    )
    db = Database()
    db.add_telegram_user(user)
    logger.info(f"User {user_info.username} ({chat_id}) started the bot.")
    try:
        await update.message.reply_text(
            "✅ Welcome to Pigeon Feed! You are now subscribed to receive content notifications."
        )
    except Forbidden:
        logger.warning(
            f"Bot was blocked by user {chat_id}. Could not send welcome message. Deactivating user."
        )
        db.set_telegram_user_active_status(chat_id, is_active=False)

async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /stop command to let users unsubscribe."""
    if not update.message:
        return
    chat_id = update.message.chat_id
    db = Database()
    db.set_telegram_user_active_status(chat_id, is_active=False)
    logger.info(f"User ({chat_id}) unsubscribed via /stop.")
    try:
        await update.message.reply_text(
            "You have been unsubscribed from notifications. Type /start to subscribe again."
        )
    except Forbidden:
        logger.warning(
            f"Bot was blocked by user {chat_id}. Could not send /stop confirmation."
        )

async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /add <username> command to add a new channel to the database."""
    if not update.message:
        return
    chat_id = update.message.chat_id
    db = Database()
    args = context.args
    if not args:
        try:
            await update.message.reply_text("Usage: /add <channel_username>")
        except Forbidden:
            logger.warning(
                f"Bot was blocked by user {chat_id}. Could not send usage instructions for /add."
            )
            db.set_telegram_user_active_status(chat_id, is_active=False)
        return
    username = args[0].strip().lstrip("@")
    try:
        new_channel = ChannelSchema(id=username)
        db.add_channel(new_channel)
        logger.info(f"✅ Successfully queued new channel: @{username}")
        await update.message.reply_text(
            f"✅ Channel '@{username}' has been added and queued for processing."
        )
    except Exception as e:
        logger.error(f"❌ Failed to add channel @{username}. Error: {e}")
        try:
            await update.message.reply_text(
                f"❌ Failed to add channel '@{username}'. Error: {e}"
            )
        except Forbidden:
            logger.warning(
                f"Bot was blocked by user {chat_id}. Could not send error message for /add."
            )
            db.set_telegram_user_active_status(chat_id, is_active=False)

def main() -> None:
    """Main function to SET UP the bot, but not run it."""
    if not Config.TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is not set. Bot listener cannot start.")
        return None

    application = Application.builder().token(Config.TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("stop", stop_command))
    application.add_handler(CommandHandler("add", add_command))
    return application


if __name__ == "__main__":
    app = main()
    if app:
        # Get Render's PORT and your WEBHOOK_URL from the environment
        PORT = int(os.environ.get("PORT", 8443))
        WEBHOOK_URL = os.environ.get("WEBHOOK_URL")

        if not WEBHOOK_URL:
            logger.error("WEBHOOK_URL environment variable not set. Cannot start.")
        else:
            # Use a secret path based on the bot token for security
            url_path = Config.TELEGRAM_BOT_TOKEN.split(":")[-1]
            
            logger.info(f"🤖 Telegram bot listener starting on port {PORT}...")
            
            app.run_webhook(
                listen="0.0.0.0",
                port=PORT,
                url_path=url_path,
                webhook_url=f"{WEBHOOK_URL}/{url_path}"
            )