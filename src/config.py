import os
import json
import base64
from dotenv import load_dotenv
import logging
import random
import threading
import sys
from pythonjsonlogger import jsonlogger

# load_dotenv() # Not needed if we are strictly using secrets.json / OCI now, but kept if you have other uses.
load_dotenv()

# 2. Determine Mode
APP_MODE = os.getenv("APP_MODE")

def parse_and_inject(data):
    """
    The Universal Adapter.
    Takes a Python Dictionary (nested structure) and flattens it 
    into the Environment Variables the app expects.
    """
    env_updates = {}
    
    try:
        # --- 1. DATABASES ---
        # Handle Localhost fix for Docker (only needed if running local mongo)
        mongo = data.get("databases", {}).get("mongo_uri", "")
        if "localhost" in mongo:
            print("   ⚠️  Swapping 'localhost' for 'host.docker.internal' in Mongo URI.")
            mongo = mongo.replace("localhost", "host.docker.internal")
        env_updates["MONGO_URI"] = mongo

        # --- 2. TELEGRAM ---
        tg = data.get("telegram", {})
        env_updates["TELEGRAM_BOT_TOKEN"] = tg.get("bot_token", "")
        env_updates["TELEGRAM_CHAT_ID"] = tg.get("chat_id", "")

        # --- 3. LLM: GEMINI (SMART SORTING) ---
        gemini_list = data.get("llm", {}).get("gemini", [])
        
        general_keys = []
        digest_key = None
        summarizer_key = None

        for item in gemini_list:
            key = item.get("key")
            purposes = item.get("purpose", [])
            
            if not key: continue

            # Assign specific roles
            if "digest" in purposes:
                digest_key = key
            
            if "final_summarizer" in purposes:
                summarizer_key = key
            
            # Add to general rotation pool
            if "general" in purposes:
                general_keys.append(key)
        
        # Fallbacks: If no specific key found, use the first available general key (useful for Dev)
        if not digest_key and general_keys: digest_key = general_keys[0]
        if not summarizer_key and general_keys: summarizer_key = general_keys[0]

        env_updates["GEMINI_API_KEYS"] = ",".join(general_keys)
        env_updates["GEMINI_API_KEY_DIGEST"] = digest_key
        env_updates["GEMINI_API_KEY_FINAL_SUMMARIZER"] = summarizer_key

        # --- 4. LLM: GROQ ---
        groq_list = data.get("llm", {}).get("groq", [])
        # Simply collect all Groq keys
        groq_keys = [item["key"] for item in groq_list if "key" in item]
        env_updates["GROQ_API_KEYS"] = ",".join(groq_keys)

        # --- 5. INSTAGRAM ---
        insta_accounts = data.get("instagram", {}).get("accounts", [])
        env_updates["INSTA_USERNAMES"] = ",".join([acc["username"] for acc in insta_accounts])
        env_updates["INSTA_PASSWORDS"] = ",".join([acc["password"] for acc in insta_accounts])

        # --- 6. EXTERNAL ---
        ext = data.get("external", {})
        env_updates["QDRANT_URL"] = ext.get("qdrant_url", "")
        env_updates["QDRANT_API_KEY"] = ext.get("qdrant_api_key", "")

        # --- 7. URLs (Localhost Fix) ---
        urls = data.get("urls", {})
        
        bot_url = urls.get("bot_service_url", "")
        if "localhost" in bot_url: bot_url = bot_url.replace("localhost", "host.docker.internal")
        env_updates["BOT_SERVICE_URL"] = bot_url

        claw_url = urls.get("pigeon_claw_api_url", "")
        if "localhost" in claw_url: claw_url = claw_url.replace("localhost", "host.docker.internal")
        env_updates["PIGEON_CLAW_API_URL"] = claw_url

        # --- 8. INTERNAL ---
        internal = data.get("internal", {})
        env_updates["WORKER_API_KEY"] = internal.get("worker_api_key", "")
        env_updates["PIGEON_CLAW_API_KEY"] = internal.get("pigeon_claw_api_key", "")

        # --- 9. FLAGS ---
        flags = data.get("flags", {})
        env_updates["LOG_LEVEL"] = flags.get("log_level", "INFO")

        # --- INJECT ---
        count = 0
        for key, value in env_updates.items():
            if value:
                os.environ[key] = str(value)
                count += 1
        return count

    except Exception as e:
        print(f"❌ ERROR parsing secrets JSON: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

def load_secrets():
    if APP_MODE == "dev":
        secret_file = "secrets.dev.json"
        print(f"🔧 Mode is DEV. Loading: {secret_file}")
        
        if not os.path.exists(secret_file):
            print(f"❌ CRITICAL: '{secret_file}' missing!")
            sys.exit(1)
            
        with open(secret_file, "r") as f:
            data = json.load(f)
            count = parse_and_inject(data)
            print(f"✅ Injected {count} secrets from Dev JSON.")

    elif APP_MODE == "prod":
        print("🔒 Mode is PROD. Loading from OCI Vault...")
        secret_id = os.getenv("OCI_SECRET_ID")
        
        if not secret_id:
            print("❌ CRITICAL: OCI_SECRET_ID missing.")
            sys.exit(1)

        try:
            import oci
            signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
            client = oci.secrets.SecretsClient({}, signer=signer)
            
            response = client.get_secret_bundle(secret_id)
            base64_payload = response.data.secret_bundle_content.content
            secret_str = base64.b64decode(base64_payload).decode('utf-8')
            
            # OCI returns the raw JSON string (your nested structure)
            data = json.loads(secret_str)
            count = parse_and_inject(data)
            print(f"✅ Injected {count} secrets from OCI Vault.")
            
        except Exception as e:
            print(f"❌ CRITICAL ERROR loading OCI secrets: {e}")
            sys.exit(1)
    else:
        print(f"❌ UNKNOWN MODE: {APP_MODE}. Exiting.")
        sys.exit(1)

# Execute Loading
load_secrets()

key_lock = threading.Lock()

class Config:
    # Expose the mode for other parts of the app if needed
    APP_MODE = APP_MODE
    
    _usernames_str = os.getenv("INSTA_USERNAMES")
    _passwords_str = os.getenv("INSTA_PASSWORDS")

    INSTA_USERNAMES = ([u.strip() for u in _usernames_str.split(",")] if _usernames_str else [])
    INSTA_PASSWORDS = ([p.strip() for p in _passwords_str.split(",")] if _passwords_str else [])
    INSTA_ACCOUNTS = list(zip(INSTA_USERNAMES, INSTA_PASSWORDS))

    _groq_keys_str = os.getenv("GROQ_API_KEYS")
    GROQ_API_KEYS = ([k.strip() for k in _groq_keys_str.split(",")] if _groq_keys_str else [])
    _current_groq_key_index = 0

    # These are now correctly populated by the smart parser
    GEMINI_API_KEY_DIGEST = os.getenv("GEMINI_API_KEY_DIGEST")
    GEMINI_API_KEY_FINAL_SUMMARIZER = os.getenv("GEMINI_API_KEY_FINAL_SUMMARIZER")
    
    _api_keys_str = os.getenv("GEMINI_API_KEYS")
    GEMINI_API_KEYS = ([k.strip() for k in _api_keys_str.split(",")] if _api_keys_str else [])
    _current_api_key_index = 0

    MONGO_URI = os.getenv("MONGO_URI")
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
    
    BOT_SERVICE_URL = os.getenv("BOT_SERVICE_URL")
    PIGEON_CLAW_API_URL = os.getenv("PIGEON_CLAW_API_URL")

    WORKER_API_KEY = os.getenv("WORKER_API_KEY")
    PIGEON_CLAW_API_KEY = os.getenv("PIGEON_CLAW_API_KEY")

    QDRANT_URL = os.getenv("QDRANT_URL")
    QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

    TEMP_DIR = "temp_files"
    
    _log_level_str = os.getenv("LOG_LEVEL", "INFO")
    LOG_LEVEL = getattr(logging, _log_level_str.upper(), logging.INFO)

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
            logger.error("GEMINI API keys not configured", extra={
                "config_key": "GEMINI_API_KEYS",
                "event_category": "configuration",
                "status": "failed"
            })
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
                logger.warning("Unable to switch GEMINI API key", extra={
                    "reason": "insufficient_keys",
                    "event_category": "configuration"
                })
                return False

            Config._current_api_key_index = (Config._current_api_key_index + 1) % len(Config.GEMINI_API_KEYS)
            logger.info("Switched GEMINI API key", extra={
                "key_index": Config._current_api_key_index,
                "total_keys": len(Config.GEMINI_API_KEYS),
                "event_category": "configuration",
                "status": "success"
            })
            return True

    # --- NEW: GROQ KEY METHODS ---
    @staticmethod
    def get_current_groq_key():
        """Returns the current GROQ API key from the list."""
        if not Config.GROQ_API_KEYS:
            logger.error("GROQ API keys not configured", extra={
                "config_key": "GROQ_API_KEYS",
                "event_category": "configuration",
                "status": "failed"
            })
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
                logger.warning("Unable to switch GROQ API key", extra={
                    "reason": "insufficient_keys",
                    "event_category": "configuration"
                })
                return False

            Config._current_groq_key_index = (Config._current_groq_key_index + 1) % len(Config.GROQ_API_KEYS)
            logger.info("Switched GROQ API key", extra={
                "key_index": Config._current_groq_key_index,
                "total_keys": len(Config.GROQ_API_KEYS),
                "event_category": "configuration",
                "status": "success"
            })
            return True

    @staticmethod
    def validate():
        missing = []
        if not Config.INSTA_USERNAMES: missing.append("INSTA_USERNAMES")
        if not Config.GEMINI_API_KEYS: missing.append("GEMINI_API_KEYS")
        if not Config.GROQ_API_KEYS: missing.append("GROQ_API_KEYS")
        if not Config.MONGO_URI: missing.append("MONGO_URI")
        if not Config.TELEGRAM_CHAT_ID: missing.append("TELEGRAM_CHAT_ID")
        if not Config.TELEGRAM_BOT_TOKEN: missing.append("TELEGRAM_BOT_TOKEN")
        if not Config.WORKER_API_KEY: missing.append("WORKER_API_KEY")
        if not Config.PIGEON_CLAW_API_KEY: missing.append("PIGEON_CLAW_API_KEY")
        if not Config.PIGEON_CLAW_API_URL: missing.append("PIGEON_CLAW_API_URL")
        if not Config.QDRANT_URL: missing.append("QDRANT_URL")
        if not Config.QDRANT_API_KEY: missing.append("QDRANT_API_KEY")
        if not Config.BOT_SERVICE_URL: missing.append("BOT_SERVICE_URL")

        if missing:
             raise ValueError(f"Missing required configuration: {', '.join(missing)}")

# --- LOGGING CONFIGURATION (JSON for Grafana) ---

# 1. Get the Root Logger (this affects ALL modules)
root_logger = logging.getLogger()

# 2. Clear any existing handlers to prevent double logging
if root_logger.handlers:
    root_logger.handlers = []

# 3. Create a StreamHandler (prints to Docker stdout)
log_handler = logging.StreamHandler(sys.stdout)

# 4. Define the JSON format
formatter = jsonlogger.JsonFormatter(
    '%(asctime)s %(levelname)s %(message)s %(name)s %(filename)s %(lineno)d',
    rename_fields={'asctime': 'timestamp', 'levelname': 'level'}
)

log_handler.setFormatter(formatter)

# 5. Add handler and set level
root_logger.addHandler(log_handler)
root_logger.setLevel(Config.LOG_LEVEL)

# 6. Expose a logger for this file specifically
logger = logging.getLogger(__name__)

os.makedirs(Config.TEMP_DIR, exist_ok=True)