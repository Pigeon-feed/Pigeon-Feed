import re
from telegram import Update
from telegram.error import Forbidden
from telegram.ext import Application, CommandHandler, ContextTypes

# Import your database and schema
from src.database.db import Database
from src.database.schemas import TelegramUserSchema, ChannelSchema, KeywordSchema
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
    """
    Handles:
    /add channel <platform> "<channel_username>"
    /add keyword "<keyword>" <fetch_frequency_hours> <posts_to_fetch> <priority>
    """
    if not update.message:
        return

    chat_id = update.message.chat_id
    db = Database()
    args = context.args

    usage_msg = (
        "Usage:\n"
        '/add channel <platform> "<channel_username>"\n'
        '/add keyword "<keyword>" <fetch_frequency_hours> <posts_to_fetch> <priority>'
    )

    if not args or args[0].lower() not in ["channel", "keyword"]:
        try:
            await update.message.reply_text(usage_msg)
        except Forbidden:
            logger.warning(
                f"Bot was blocked by user {chat_id}. Could not send usage instructions for /add."
            )
            db.set_telegram_user_active_status(chat_id, is_active=False)
        return

    if args[0].lower() == "keyword":
        # /add keyword "<keyword>" <fetch_frequency_hours> <posts_to_fetch> <priority>
        if len(args) < 5:
            await update.message.reply_text(usage_msg)
            return

        keyword_match = re.match(r'^"(.+)"$', args[1])
        if not keyword_match:
            await update.message.reply_text(
                'Keyword must be enclosed in double quotes, e.g. "artificial intelligence"'
            )
            return
        keyword = keyword_match.group(1)

        try:
            fetch_frequency_hours = int(args[2])
            posts_to_fetch = int(args[3])
            priority = int(args[4])
        except ValueError:
            await update.message.reply_text(
                "fetch_frequency_hours, posts_to_fetch, and priority must be integers."
            )
            return

        try:
            new_keyword = KeywordSchema(
                id=keyword,
                fetch_frequency_hours=fetch_frequency_hours,
                posts_to_fetch=posts_to_fetch,
                priority=priority,
                is_active=True,
            )
            db.add_keyword(new_keyword)
            logger.info(f"✅ Successfully added new keyword: '{keyword}'")
            await update.message.reply_text(
                f"✅ Keyword '{keyword}' has been added and queued for processing."
            )
        except Exception as e:
            logger.error(f"❌ Failed to add keyword '{keyword}'. Error: {e}")
            try:
                await update.message.reply_text(
                    f"❌ Failed to add keyword '{keyword}'. Error: {e}"
                )
            except Forbidden:
                logger.warning(
                    f"Bot was blocked by user {chat_id}. Could not send error message for /add keyword."
                )
                db.set_telegram_user_active_status(chat_id, is_active=False)
        return

    # /add channel <platform> "<channel_username>"
    if len(args) < 3:
        await update.message.reply_text(usage_msg)
        return

    platform = args[1].lower()
    if platform not in ["instagram", "twitter"]:
        await update.message.reply_text("Platform must be 'instagram' or 'twitter'.")
        return

    username_match = re.match(r'^"(.+)"$', args[2])
    if not username_match:
        await update.message.reply_text(
            'Channel username must be enclosed in double quotes, e.g. "some_channel"'
        )
        return
    username = username_match.group(1).strip().lstrip("@")
    try:
        new_channel = ChannelSchema(id=username, platform=platform)
        db.add_channel(new_channel)
        logger.info(f"✅ Successfully queued new channel: @{username} on {platform}")
        await update.message.reply_text(
            f"✅ Channel '@{username}' on {platform} has been added and queued for processing."
        )
    except Exception as e:
        logger.error(f"❌ Failed to add channel @{username} on {platform}. Error: {e}")
        try:
            await update.message.reply_text(
                f"❌ Failed to add channel '@{username}' on {platform}. Error: {e}"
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

    logger.info("🤖 Telegram bot listener is starting...")
    application.run_polling(stop_signals=None)


if __name__ == "__main__":
    main()
