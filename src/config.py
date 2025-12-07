import os
from dotenv import load_dotenv
import logging
import random
import threading

load_dotenv()

# A lock to ensure that the key index is updated atomically in a multi-threaded environment.
key_lock = threading.Lock()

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

    # --- UPDATED: GROQ KEYS SETUP ---
    _groq_keys_str = os.getenv("GROQ_API_KEYS" if os.getenv("DEVELOPMENT_MODE") != "1" else "GROQ_API_KEY_DEV")
    GROQ_API_KEYS = (
        [k.strip() for k in _groq_keys_str.split(",")] if _groq_keys_str else []
    )
    # Initialize the index for the current Groq API key.
    _current_groq_key_index = 0

    # --- GEMINI KEYS SETUP ---
    GEMINI_API_KEY_DIGEST = os.getenv("GEMINI_API_KEY_DIGEST") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GEMINI_API_KEY_DEV")
    GEMINI_API_KEY_FINAL_SUMMARIZER = os.getenv("GEMINI_API_KEY_FINAL_SUMMARIZER") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GEMINI_API_KEY_DEV")
    _api_keys_str = os.getenv("GEMINI_API_KEYS") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GEMINI_API_KEY_DEV")
    GEMINI_API_KEYS = (
        [k.strip() for k in _api_keys_str.split(",")] if _api_keys_str else []
    )

    # Initialize the index for the current Gemini API key.
    _current_api_key_index = 0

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
    
    QDRANT_URL = os.getenv("QDRANT_URL", "https://YOUR-CLUSTER.cloud.qdrant.io")
    QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
    
    TEMP_DIR = "temp_files"
    LOG_LEVEL = logging.DEBUG if os.getenv("LOG_LEVEL") == "DEBUG" else logging.INFO

    @staticmethod
    def get_random_account():
        """Returns a random (username, password) tuple from the list."""
        if not Config.INSTA_ACCOUNTS:
            return None, None
        return random.choice(Config.INSTA_ACCOUNTS)

    # --- GEMINI KEY METHODS ---
    @staticmethod
    def get_current_api_key():
        """Returns the current GEMINI API key from the list."""
        if not Config.GEMINI_API_KEYS:
            logger.error("No GEMINI_API_KEYS found in .env file!")
            return None
        
        with key_lock:
            key_index = Config._current_api_key_index % len(Config.GEMINI_API_KEYS)
            selected_key = Config.GEMINI_API_KEYS[key_index]
            # logger.debug(f"Using GEMINI API Key at index {key_index}.") # Optional debug
            return selected_key

    @staticmethod
    def switch_to_next_api_key():
        """Rotates to the next GEMINI API key."""
        with key_lock:
            if not Config.GEMINI_API_KEYS or len(Config.GEMINI_API_KEYS) <= 1:
                logger.warning("No other GEMINI API keys to switch to.")
                return False

            Config._current_api_key_index = (Config._current_api_key_index + 1) % len(Config.GEMINI_API_KEYS)
            logger.info(f"Switched to new GEMINI API Key at index {Config._current_api_key_index}.")
            return True

    # --- NEW: GROQ KEY METHODS ---
    @staticmethod
    def get_current_groq_key():
        """Returns the current GROQ API key from the list."""
        if not Config.GROQ_API_KEYS:
            logger.error("No GROQ_API_KEYS found in .env file!")
            return None
        
        with key_lock:
            key_index = Config._current_groq_key_index % len(Config.GROQ_API_KEYS)
            selected_key = Config.GROQ_API_KEYS[key_index]
            return selected_key

    @staticmethod
    def switch_to_next_groq_key():
        """Rotates to the next GROQ API key."""
        with key_lock:
            if not Config.GROQ_API_KEYS or len(Config.GROQ_API_KEYS) <= 1:
                logger.warning("No other GROQ API keys to switch to.")
                return False

            Config._current_groq_key_index = (Config._current_groq_key_index + 1) % len(Config.GROQ_API_KEYS)
            logger.info(f"Switched to new GROQ API Key at index {Config._current_groq_key_index}.")
            return True

    @staticmethod
    def validate():
        if not all(
            [
                Config.INSTA_USERNAMES,
                Config.INSTA_PASSWORDS,
                Config.GEMINI_API_KEYS,
                Config.GROQ_API_KEYS, # Added validation for Groq
                Config.MONGO_URI,
                Config.TELEGRAM_CHAT_ID,
                Config.TELEGRAM_BOT_TOKEN,
            ]
        ):
            raise ValueError(
                "Missing required env vars in .env (check GEMINI_API_KEYS and GROQ_API_KEYS)"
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