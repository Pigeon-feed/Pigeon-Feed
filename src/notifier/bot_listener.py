from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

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
        is_active=True,  # Ensure user is marked active when they /start
    )

    # Save to the database
    db = Database()
    db.add_telegram_user(user)

    logger.info(f"User {user_info.username} ({chat_id}) started the bot.")
    await update.message.reply_text(
        "✅ Welcome to Pigeon Feed! You are now subscribed to receive content notifications."
    )


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles /stop command to let users unsubscribe."""
    if not update.message:
        return

    chat_id = update.message.chat_id
    db = Database()
    db.set_telegram_user_active_status(chat_id, is_active=False)

    logger.info(f"User ({chat_id}) unsubscribed via /stop.")
    await update.message.reply_text(
        "You have been unsubscribed from notifications. Type /start to subscribe again."
    )


async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles /add <username> command to add a new channel to the database.
    """
    if not update.message:
        return

    args = context.args
    if not args:
        await update.message.reply_text("Usage: /add <channel_username>")
        return

    username = args[0].strip().lstrip("@")
    db = Database()
    try:
        new_channel = ChannelSchema(id=username)
        db.add_channel(new_channel)
        logger.info(f"✅ Successfully queued new channel: @{username}")
        await update.message.reply_text(
            f"✅ Channel '@{username}' has been added and queued for processing."
        )
    except Exception as e:
        logger.error(f"❌ Failed to add channel @{username}. Error: {e}")
        await update.message.reply_text(
            f"❌ Failed to add channel '@{username}'. Error: {e}"
        )


def main() -> None:
    """Main function to run the bot listener."""
    if not Config.TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is not set. Bot listener cannot start.")
        return

    application = Application.builder().token(Config.TELEGRAM_BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("stop", stop_command))
    application.add_handler(CommandHandler("add", add_command))

    logger.info("🤖 Telegram bot listener is starting...")
    application.run_polling()


if __name__ == "__main__":
    main()
