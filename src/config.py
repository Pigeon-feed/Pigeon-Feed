import os
import json
import base64
from dotenv import load_dotenv
import logging
import random
import threading
# --- NEW IMPORT ---
from pythonjsonlogger import jsonlogger
import sys

# load_dotenv() # Not needed if we are strictly using secrets.json / OCI now, but kept if you have other uses.

# --- 1. DETERMINE MODE FROM CLI ARGS (Run immediately) ---
RUN_MODE = os.getenv("APP_MODE", "prod").lower()

if "--mode" in sys.argv:
    try:
        idx = sys.argv.index("--mode")
        if idx + 1 < len(sys.argv):
            RUN_MODE = sys.argv[idx + 1].lower()
    except ValueError:
        pass

def load_secrets(mode):
    """
    Logic:
    - If mode='dev': Only load secrets.dev.json.
    - If mode='prod': 
        1. Try OCI Vault.
        2. If OCI fails/missing, fallback to secrets.json.
    """
    secrets_data = {}

    # --- CASE 1: DEVELOPMENT ---
    if mode == "dev":
        print("[DEV] Loading local secrets.dev.json...")
        try:
            with open("secrets.dev.json", "r") as f:
                return json.load(f)
        except FileNotFoundError:
            print("CRITICAL: secrets.dev.json not found!")
            sys.exit(1)
        except json.JSONDecodeError as e:
            print(f"CRITICAL: Invalid JSON in secrets.dev.json: {e}")
            sys.exit(1)

    # --- CASE 2: PRODUCTION (OCI -> Fallback File) ---
    print("[PROD] Initializing...")
    
    # Attempt 1: OCI Vault
    secret_id = os.getenv("OCI_SECRET_ID")
    if secret_id:
        print("[PROD] OCI_SECRET_ID found. Attempting to fetch from Vault...")
        try:
            import oci
            # Use Instance Principal (server) or Config File (local if configured)
            try:
                signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
                client = oci.secrets.SecretsClient({}, signer=signer)
            except Exception:
                # Fallback for local testing of Prod OCI (if you have ~/.oci/config)
                client = oci.secrets.SecretsClient(oci.config.from_file())

            response = client.get_secret_bundle(secret_id)
            base64_payload = response.data.secret_bundle_content.content
            secret_str = base64.b64decode(base64_payload).decode('utf-8')
            
            print("[PROD] Success: Loaded secrets from OCI Vault.")
            return json.loads(secret_str)
        except Exception as e:
            print(f"[PROD] Warning: OCI Vault fetch failed ({e}).")
            # Don't exit yet! Fall through to file check.
    else:
        print("[PROD] No OCI_SECRET_ID env var found. Skipping Vault.")

    # Attempt 2: Local secrets.json Fallback
    print("[PROD] Attempting fallback to local 'secrets.json'...")
    try:
        with open("secrets.json", "r") as f:
            print("[PROD] Success: Loaded secrets from local secrets.json.")
            return json.load(f)
    except FileNotFoundError:
        print("CRITICAL [PROD]: OCI failed AND secrets.json not found.")
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"CRITICAL [PROD]: Invalid JSON in secrets.json: {e}")
        sys.exit(1)

    return secrets_data

# --- LOAD SECRETS ONCE ---
SECRETS = load_secrets(RUN_MODE)

# A lock to ensure that the key index is updated atomically in a multi-threaded environment.
key_lock = threading.Lock()

class Config:
    # --- MAPPING: Instagram ---
    # Parses the list of objects from JSON: [{"username": "...", "password": "..."}]
    _insta_accounts_data = SECRETS.get("instagram", {}).get("accounts", [])
    
    INSTA_USERNAMES = [acc.get("username") for acc in _insta_accounts_data]
    INSTA_PASSWORDS = [acc.get("password") for acc in _insta_accounts_data]

    INSTA_ACCOUNTS = list(zip(INSTA_USERNAMES, INSTA_PASSWORDS))

    # --- UPDATED: GROQ KEYS SETUP ---
    # Parses the list of objects: [{"key": "..."}]
    _groq_data = SECRETS.get("llm", {}).get("groq", [])
    GROQ_API_KEYS = [item.get("key") for item in _groq_data if "key" in item]
    
    # Initialize the index for the current Groq API key.
    _current_groq_key_index = 0

    # --- GEMINI KEYS SETUP ---
    _gemini_data = SECRETS.get("llm", {}).get("gemini", [])
    GEMINI_API_KEYS = [item.get("key") for item in _gemini_data if "key" in item]

    # Map specific keys based on ID or usage if needed (fallback to first/last if specific IDs aren't strictly required by logic)
    # Using defaults from the list to ensure variables exist
    GEMINI_API_KEY_DIGEST = GEMINI_API_KEYS[0] if GEMINI_API_KEYS else None
    GEMINI_API_KEY_FINAL_SUMMARIZER = GEMINI_API_KEYS[-1] if GEMINI_API_KEYS else None

    # Initialize the index for the current Gemini API key.
    _current_api_key_index = 0

    FORCE_CHECK_ALL = SECRETS.get("flags", {}).get("force_check_all", 0)
    
    # --- DATABASE ---
    MONGO_URI = SECRETS.get("databases", {}).get("mongo_uri")
    
    # --- TELEGRAM ---
    TELEGRAM_BOT_TOKEN = SECRETS.get("telegram", {}).get("bot_token")
    TELEGRAM_CHAT_ID = SECRETS.get("telegram", {}).get("chat_id")
    
    # --- URLS ---
    BOT_SERVICE_URL = SECRETS.get("urls", {}).get("bot_service_url")
    PIGEON_CLAW_API_URL = SECRETS.get("urls", {}).get("pigeon_claw_api_url")
    
    # --- INTERNAL ---
    WORKER_API_KEY = SECRETS.get("internal", {}).get("worker_api_key")
    PIGEON_CLAW_API_KEY = SECRETS.get("internal", {}).get("pigeon_claw_api_key")
    
    # --- EXTERNAL ---
    QDRANT_URL = SECRETS.get("external", {}).get("qdrant_url")
    QDRANT_API_KEY = SECRETS.get("external", {}).get("qdrant_api_key")
    
    TEMP_DIR = "temp_files"
    
    # --- LOGGING ---
    _log_level_str = SECRETS.get("flags", {}).get("log_level", "INFO")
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
        # 1. Define the map of "Variable Name" -> Value
        required_vars = {
            "INSTA_USERNAMES": Config.INSTA_USERNAMES,
            "INSTA_PASSWORDS": Config.INSTA_PASSWORDS,
            "GEMINI_API_KEYS": Config.GEMINI_API_KEYS,
            "GROQ_API_KEYS": Config.GROQ_API_KEYS,
            "MONGO_URI": Config.MONGO_URI,
            "TELEGRAM_CHAT_ID": Config.TELEGRAM_CHAT_ID,
            "TELEGRAM_BOT_TOKEN": Config.TELEGRAM_BOT_TOKEN,
            "WORKER_API_KEY": Config.WORKER_API_KEY,
            "PIGEON_CLAW_API_KEY": Config.PIGEON_CLAW_API_KEY,
            "PIGEON_CLAW_API_URL": Config.PIGEON_CLAW_API_URL,
            "QDRANT_URL": Config.QDRANT_URL,
            "QDRANT_API_KEY": Config.QDRANT_API_KEY,
            "BOT_SERVICE_URL": Config.BOT_SERVICE_URL, # Added this (was in your JSON)
        }

        # 2. Check for missing values
        missing = [key for key, value in required_vars.items() if not value]

        if missing:
            # Joins the missing keys into a readable string
            raise ValueError(f"CRITICAL: Missing required secrets: {', '.join(missing)}")

        # 3. Check for Logic Errors (Mismatching lists)
        if len(Config.INSTA_USERNAMES) != len(Config.INSTA_PASSWORDS):
            raise ValueError(
                "CRITICAL: INSTA_USERNAMES and INSTA_PASSWORDS lists must have the same length."
            )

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