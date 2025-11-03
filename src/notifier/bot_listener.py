import sys
import os
from telegram import Update
from telegram.error import Forbidden
from telegram.ext import Application, CommandHandler, ContextTypes

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Import your database and schema
from src.database.db import Database
from src.database.schemas import TelegramUserSchema, ChannelSchema
from src.config import Config, logger


# --- Command Handlers ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles the /start command, saves the user to the DB, and makes them active."""
    if not update.message or not update.message.from_user:
        return
    user_info = update.message.from_user
    chat_id = update.message.chat_id

    # Create a schema instance with the user's data
    user = TelegramUserSchema(
        _id=chat_id,
        username=user_info.username,
        first_name=user_info.first_name,
        is_active=True,
    )

    # Save to the database
    db = Database()
    db.add_telegram_user(user)

    logger.info(f"User {user_info.username} ({chat_id}) started the bot.")

    # 2. Add error handling for the reply message
    try:
        await update.message.reply_text(
            "✅ Welcome to Pigeon Feed! You are now subscribed to receive content notifications."
        )
    except Forbidden:
        logger.warning(
            f"Bot was blocked by user {chat_id}. Could not send welcome message. Deactivating user."
        )
        # If we can't reply, they've blocked the bot, so ensure they are inactive
        db.set_telegram_user_active_status(chat_id, is_active=False)


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /stop command to let users unsubscribe."""
    if not update.message:
        return

    chat_id = update.message.chat_id
    db = Database()
    db.set_telegram_user_active_status(chat_id, is_active=False)
    logger.info(f"User ({chat_id}) unsubscribed via /stop.")

    # 3. Add error handling for the confirmation message
    try:
        await update.message.reply_text(
            "You have been unsubscribed from notifications. Type /start to subscribe again."
        )
    except Forbidden:
        logger.warning(
            f"Bot was blocked by user {chat_id}. Could not send /stop confirmation."
        )
        # The user is already marked as inactive, so we just log the error.


async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /add <username> command to add a new channel to the database."""
    if not update.message:
        return

    # 4. Add comprehensive error handling for all replies in this command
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
    """Main function to run the bot listener."""
    if not Config.TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is not set. Bot listener cannot start.")
        return

    application = Application.builder().token(Config.TELEGRAM_BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("stop", stop_command))
    application.add_handler(CommandHandler("add", add_command))

    # logger.info("🤖 Telegram bot listener is starting...")
    # application.run_polling(stop_signals=None)


if __name__ == "__main__":
    app = main()
    if app:

        if not Config.WEBHOOK_URL:
            logger.error("WEBHOOK_URL environment variable not set. Cannot start.")
        else:
            logger.info(f"🤖 Telegram bot listener starting on port {Config.PORT}...")
            # This starts the web server and tells Telegram where to send updates
            app.run_webhook(
                listen="0.0.0.0",
                port=Config.PORT,
                url_path=Config.TELEGRAM_BOT_TOKEN.split(":")[-1], # Use a secret path
                webhook_url=f"{Config.WEBHOOK_URL}/{Config.TELEGRAM_BOT_TOKEN.split(':')[-1]}"
            )