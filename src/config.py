import os
from dotenv import load_dotenv
import logging
import random
import time

load_dotenv()


class Config:
    _usernames_str = os.getenv("INSTA_USERNAMES")
    _passwords_str = os.getenv("INSTA_PASSWORDS")

    INSTA_USERNAMES = (
        [u.strip() for u in _usernames_str.split(",")] if _usernames_str else []
    )
    INSTA_PASSWORDS = (
        [p.strip() for p in _passwords_str.split(",")] if _passwords_str else []
    )

    INSTA_ACCOUNTS = list(zip(INSTA_USERNAMES, INSTA_PASSWORDS))

    GOOGLE_API_KEY_DIGEST = os.getenv("GOOGLE_API_KEY_DIGEST") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GOOGLE_API_KEY_DEV")
    GOOGLE_API_KEY_FINAL_SUMMARIZER = os.getenv("GOOGLE_API_KEY_FINAL_SUMMARIZER") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GOOGLE_API_KEY_DEV")
    _api_keys_str = os.getenv("GOOGLE_API_KEYS") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GOOGLE_API_KEY_DEV")
    GOOGLE_API_KEY = (
        [k.strip() for k in _api_keys_str.split(",")] if _api_keys_str else []
    )

    FORCE_CHECK_ALL = 0
    MONGO_URI = (
        os.getenv("MONGO_URI_DEV")
        if os.getenv("DEVELOPMENT_MODE") == "1"
        else os.getenv("MONGO_URI")
    )
    TELEGRAM_BOT_TOKEN = (
        os.getenv("TELEGRAM_BOT_TOKEN_DEV")
        if os.getenv("DEVELOPMENT_MODE") == "1"
        else os.getenv("TELEGRAM_BOT_TOKEN")
    )
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
    
    BOT_SERVICE_URL = os.getenv("BOT_SERVICE_URL_DEV") if os.getenv("DEVELOPMENT_MODE") == "1" else os.getenv("BOT_SERVICE_URL")
    WORKER_API_KEY = os.getenv("WORKER_API_KEY_DEV") if os.getenv("DEVELOPMENT_MODE") == "1" else os.getenv("WORKER_API_KEY")
    
    TEMP_DIR = "temp_files"
    LOG_LEVEL = logging.DEBUG if os.getenv("LOG_LEVEL") == "DEBUG" else logging.INFO

    @staticmethod
    def get_random_account():
        """Returns a random (username, password) tuple from the list."""
        if not Config.INSTA_ACCOUNTS:
            return None, None
        return random.choice(Config.INSTA_ACCOUNTS)

    @staticmethod
    def get_current_api_key():
        """
        Returns a Google API key from the list, rotating every 6 hours.
        This provides a stable key for a 6-hour window.
        """
        if not Config.GOOGLE_API_KEY:
            logger.error("No GOOGLE_API_KEYS found in .env file!")
            return None

        current_interval = int((time.time() / 3600) / 6)

        num_keys = len(Config.GOOGLE_API_KEY)

        key_index = current_interval % num_keys

        selected_key = Config.GOOGLE_API_KEY[key_index]
        logger.info(
            f"Using Google API Key at index {key_index} for this 6-hour interval."
        )
        return selected_key

    @staticmethod
    def validate():
        if not all(
            [
                Config.INSTA_USERNAMES,
                Config.INSTA_PASSWORDS,
                Config.GOOGLE_API_KEY,
                Config.MONGO_URI,
                Config.TELEGRAM_CHAT_ID,
                Config.TELEGRAM_BOT_TOKEN,
            ]
        ):
            raise ValueError(
                "Missing required env vars in .env (check GOOGLE_API_KEYS)"
            )
        if len(Config.INSTA_USERNAMES) != len(Config.INSTA_PASSWORDS):
            raise ValueError(
                "The number of INSTA_USERNAMES and INSTA_PASSWORDS in .env must be the same."
            )


logging.basicConfig(
    level=Config.LOG_LEVEL, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

os.makedirs(Config.TEMP_DIR, exist_ok=True)
