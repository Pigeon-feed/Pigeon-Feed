# In your ORIGINAL project: src/notifier/bot_api_client.py
import requests
from src.config import Config
from src.logging_config import get_category_logger

# Use a category logger for API logs
logger = get_category_logger("api")

class BotApiClient:
    def __init__(self):
        self.base_url = Config.BOT_SERVICE_URL
        self.api_key = Config.WORKER_API_KEY
        
        if not self.base_url or not self.api_key:
            raise ValueError("BOT_SERVICE_URL and WORKER_API_KEY must be set in the project configuration.")
            
        self.headers = {"Authorization": f"Bearer {self.api_key}"}

    def send_broadcast(self, message: str, parse_mode: str = "HTML") -> bool:
        """Triggers a generic broadcast on the Bot Service."""
        url = f"{self.base_url}/api/v1/broadcast"
        payload = {"message_text": message, "parse_mode": parse_mode}
        
        try:
            response = requests.post(url, json=payload, headers=self.headers, timeout=(5, 30))
            if response.status_code == 200:
                # Keep this log general as it's used by alerts too
                logger.info("Successfully sent broadcast request to Bot Service.")
                return True
            else:
                logger.error(f"Failed to trigger broadcast: {response.status_code} - {response.text}")
                return False
        except requests.RequestException as e:
            logger.error(f"Error connecting to Bot Service API: {e}")
            return False
        
    def send_processed_job_alert(self, job_data: dict) -> bool:
        """Sends a structured, processed job alert to the Bot Service."""
        url = f"{self.base_url}/api/v1/job-alert"
        
        logger.info(f"Sending processed job alert to Bot Service for job: {job_data.get('id')}")
        
        try:
            response = requests.post(url, json=job_data, headers=self.headers, timeout=15)
            if response.status_code == 200:
                logger.info("Successfully sent job alert request to Bot Service.")
                return True
            else:
                logger.error(f"Failed to trigger job alert: {response.status_code} - {response.text}")
                return False
        except requests.RequestException as e:
            logger.error(f"Error connecting to Bot Service API for job alert: {e}")
            return False

    # --- NEW METHODS FOR SPECIFIC ALERTS ---

    def send_session_invalid_alert(self) -> bool:
        """Sends a pre-defined 'session invalid' alert via the Bot Service."""
        logger.info("Sending 'session invalid' alert via Bot Service API...")
        message = (
            "<b>⚠️ INSTAGRAM SESSION INVALID ⚠️</b>\n\n"
            "The saved `session.json` file is invalid or expired. "
            "The system will now attempt to log in using fallback credentials.\n\n"
            "<i>If fallback fails, manual intervention will be required.</i>"
        )
        return self.send_broadcast(message=message, parse_mode="HTML")

    def send_session_stale_alert(self) -> bool:
        """Sends a pre-defined 'session stale' alert via the Bot Service."""
        logger.info("Sending 'session stale' alert via Bot Service API...")
        message = (
            "<b>🟡 INSTAGRAM SESSION STALE 🟡</b>\n\n"
            "The previously valid session has expired (received a 401 Unauthorized error). "
            "The system is deleting the stale session and attempting to re-login with fallback credentials.\n\n"
            "<i>This is often an automatic recovery process.</i>"
        )
        return self.send_broadcast(message=message, parse_mode="HTML")

    def send_total_login_failure_alert(self) -> bool:
        """Sends a pre-defined 'total login failure' alert via the Bot Service."""
        logger.info("Sending 'total login failure' alert via Bot Service API...")
        message = (
            "<b>🚨 CRITICAL: INSTAGRAM LOGIN FAILED 🚨</b>\n\n"
            "All login methods have failed:\n"
            "• The saved session was invalid.\n"
            "• All fallback password logins also failed.\n\n"
            "<b>ACTION REQUIRED:</b> The discoverer cannot run. You must manually create a new `session.json` file to restore service."
        )
        return self.send_broadcast(message=message, parse_mode="HTML")
    
    def send_all_api_keys_exhausted_alert(self) -> bool:
        """Sends a pre-defined 'all API keys exhausted' alert via the Bot Service."""
        logger.info("Sending 'all API keys exhausted' alert via Bot Service API...")
        message = (
            "<b>🚨 CRITICAL: ALL GEMINI API KEYS EXHAUSTED 🚨</b>\n\n"
            "All configured GEMINI API keys have hit their rate limits (429 errors).\n\n"
            "<b>ACTION REQUIRED:</b> You must add new GEMINI API keys to the configuration to restore AI functionality."
        )
        return self.send_broadcast(message=message, parse_mode="HTML")
    
    def send_groq_api_key_failed_alert(self) -> bool:
        message = (
            "<b>⚠️ WARNING: GROQ API FAILED ⚠️</b>\n\n"
            "The primary Groq API key has failed (likely due to a rate limit or invalid key).\n\n"
            "<b>ACTION:</b> The system is now falling back to the Gemini API keys. Check the Groq key or dashboard."
        )
        return self.send_broadcast(message=message, parse_mode="HTML")