import os
from dotenv import load_dotenv
import logging
import random

load_dotenv()

class Config:
    # Load comma-separated strings from .env
    _usernames_str = os.getenv("INSTA_USERNAMES")
    _passwords_str = os.getenv("INSTA_PASSWORDS")

    # Split them into lists
    INSTA_USERNAMES = [u.strip() for u in _usernames_str.split(',')] if _usernames_str else []
    INSTA_PASSWORDS = [p.strip() for p in _passwords_str.split(',')] if _passwords_str else []

    # Combine them into a list of account dictionaries
    INSTA_ACCOUNTS = list(zip(INSTA_USERNAMES, INSTA_PASSWORDS))

    GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
    FORCE_CHECK_ALL = 1
    MONGO_URI = os.getenv("MONGO_URI")
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
    TEMP_DIR = "temp_files"
    LOG_LEVEL = logging.INFO

    @staticmethod
    def get_random_account():
        """Returns a random (username, password) tuple from the list."""
        if not Config.INSTA_ACCOUNTS:
            return None, None
        return random.choice(Config.INSTA_ACCOUNTS)

    @staticmethod
    def validate():
        if not all([Config.INSTA_USERNAMES, Config.INSTA_PASSWORDS, Config.GOOGLE_API_KEY, Config.MONGO_URI, Config.TELEGRAM_CHAT_ID, Config.TELEGRAM_BOT_TOKEN]):
            raise ValueError("Missing required env vars in .env")
        if len(Config.INSTA_USERNAMES) != len(Config.INSTA_PASSWORDS):
            raise ValueError("The number of INSTA_USERNAMES and INSTA_PASSWORDS in .env must be the same.")

# Setup logging
logging.basicConfig(level=Config.LOG_LEVEL, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# Create temp dir
os.makedirs(Config.TEMP_DIR, exist_ok=True)