"""Single consolidated feed->bot client for the delivery worker.

Replaces the two divergent paths (notifier/bot_api_client.send_processed_job_alert +
job_worker.send_job_alert_to_bot). Synchronous (the delivery worker runs on a
scheduler thread), posts a processed job to the bot's /api/v1/job-alert endpoint.
"""
from typing import Dict

from src.config import Config, logger


def job_payload(doc: Dict) -> Dict:
    """Map a job document to the bot's job-alert payload."""
    return {
        "id": doc.get("_id"),
        "dedup_key": doc.get("dedup_key"),   # bot uses this for per-user fingerprint dedup
        "title": doc.get("title"),
        "job_url": doc.get("job_url"),
        "company": doc.get("company"),
        "category": doc.get("category"),
        "location": doc.get("location"),
        "job_type": doc.get("job_type"),
        "experience_required": doc.get("experience_required"),
        "salary_range": doc.get("salary_range"),
        "job_summary": doc.get("job_summary"),
        "tech_stack_must_have": doc.get("tech_stack_must_have") or [],
        "tech_stack_good_to_have": doc.get("tech_stack_good_to_have") or [],
    }


class BotClient:
    def __init__(self):
        self.url = Config.BOT_SERVICE_URL
        self.key = Config.WORKER_API_KEY

    def post_job_alert(self, payload: Dict, timeout: int = 15) -> bool:
        if not self.url:
            return False
        try:
            from curl_cffi import requests as creq
            r = creq.post(
                f"{self.url}/api/v1/job-alert",
                json=payload,
                headers={"Authorization": f"Bearer {self.key}",
                         "User-Agent": "PigeonFeed-Delivery/1.0"},
                timeout=timeout,
            )
            if r.status_code != 200:
                logger.warning("Bot job-alert non-200", extra={
                    "service": "Delivery", "status_code": r.status_code,
                    "job_id": payload.get("id")})
                return False
            return True
        except Exception as e:
            logger.warning("Bot job-alert error", extra={
                "service": "Delivery", "error_type": type(e).__name__,
                "error": str(e)[:150], "job_id": payload.get("id")})
            return False
