import requests
from src.config import Config, logger

class BotApiClient:
    def __init__(self):
        self.base_url = Config.BOT_SERVICE_URL
        self.api_key = Config.WORKER_API_KEY
        
        if not self.base_url or not self.api_key:
            # We log a warning instead of crashing, allowing the app to run without alerts if needed
            logger.warning("BOT_SERVICE_URL or WORKER_API_KEY not set. Alerts will fail.")
            
        self.headers = {"Authorization": f"Bearer {self.api_key}"}

    def _send_request(self, endpoint: str, payload: dict) -> bool:
        """Internal helper to handle the request logic."""
        if not self.base_url or not self.api_key:
            return False

        url = f"{self.base_url}/api/v1/{endpoint}"
        try:
            response = requests.post(url, json=payload, headers=self.headers, timeout=(5, 30))
            if response.status_code == 200:
                logger.info(f"Successfully sent {endpoint} to Bot Service.")
                return True
            else:
                logger.error(f"Failed to send {endpoint}: {response.status_code} - {response.text}")
                return False
        except requests.RequestException as e:
            logger.error(f"Error connecting to Bot Service API ({endpoint}): {e}")
            return False

    def send_broadcast(self, message: str, parse_mode: str = "HTML") -> bool:
        """Triggers a generic broadcast on the Bot Service."""
        return self._send_request("broadcast", {"message_text": message, "parse_mode": parse_mode})
        
    def send_processed_job_alert(self, job_data: dict, job_id: str) -> bool:
        """Sends a structured, processed job alert to the Bot Service."""
        # Using a dedicated try/except here because the endpoint expects raw job_data, not a wrapped payload
        url = f"{self.base_url}/api/v1/job-alert"
        logger.info(f"Sending processed job alert", extra={"job_id": job_id, "event_category": "job_alert", "status": "sending"})
        try:
            response = requests.post(url, json=job_data, job_id=job_id, headers=self.headers, timeout=15)
            if response.status_code == 200:
                logger.info("Successfully sent job alert.")
                return True
            else:
                logger.error(f"Failed job alert", extra={
                    "job_id": job_id,
                    "event_category": "job_alert",
                    "status_code": response.status_code,
                    "response_text": response.text,
                })
                return False
        except requests.RequestException as e:
            logger.error(f"Connection error for job alert: {e}")
            return False

    def send_admin_alert(self, message: str, parse_mode: str = "HTML") -> bool:
        """Sends an admin-only alert via the Bot Service."""
        return self._send_request("admin-alert", {"message_text": message, "parse_mode": parse_mode})

    # --- SPECIFIC ALERTS ---

    def send_session_invalid_alert(self) -> bool:
        message = (
            "<b>⚠️ INSTAGRAM SESSION INVALID ⚠️</b>\n\n"
            "The saved `session.json` file is invalid or expired. "
            "System will attempt fallback credentials.\n\n"
            "<i>Manual intervention may be required if fallback fails.</i>"
        )
        return self.send_admin_alert(message)

    def send_session_stale_alert(self) -> bool:
        message = (
            "<b>🟡 INSTAGRAM SESSION STALE 🟡</b>\n\n"
            "Session expired (401). Deleting stale session and re-logging in."
        )
        return self.send_admin_alert(message)

    def send_total_login_failure_alert(self) -> bool:
        message = (
            "<b>🚨 CRITICAL: INSTAGRAM LOGIN FAILED 🚨</b>\n\n"
            "All login methods failed (Session & Password).\n"
            "<b>ACTION REQUIRED:</b> Manually create a new `session.json`."
        )
        return self.send_admin_alert(message)
    
    def send_api_critical_alert(self, title: str, error_details: str, action_required: str) -> bool:
        """
        Sends a dynamic critical alert for API/AI failures.
        """
        message = (
            f"<b>🚨 CRITICAL: {title} 🚨</b>\n\n"
            f"<b>Error Details:</b>\n{error_details}\n\n"
            f"<b>ACTION REQUIRED:</b>\n{action_required}"
        )
        return self.send_admin_alert(message)

    def send_source_down_alert(self, source: str, failures: int, cooldown_until,
                               last_error: str = "") -> bool:
        """Circuit breaker opened for a source (Phase 3): it failed N runs in a row and is
        auto-paused for a cooldown. Fired once, when the breaker trips."""
        until = cooldown_until.strftime("%H:%M UTC") if cooldown_until else "?"
        message = (
            f"<b>🔴 SOURCE PAUSED: {source} 🔴</b>\n\n"
            f"Failed <b>{failures}</b> runs in a row — circuit breaker OPEN.\n"
            f"Auto-paused until <b>{until}</b> (will retry after).\n\n"
            f"<b>Last error:</b>\n<code>{(last_error or 'n/a')[:300]}</code>"
        )
        return self.send_admin_alert(message)


def try_admin_alert(send) -> bool:
    """Best-effort wrapper: build a BotApiClient + call `send(client)`; never raises
    (an alert failure must not break the pipeline run that triggered it)."""
    try:
        return bool(send(BotApiClient()))
    except Exception:
        logger.exception("Admin alert failed to send", extra={"event": "admin_alert_failed"})
        return False