"""Single consolidated feed->bot client for the delivery worker.

Replaces the two divergent paths (notifier/bot_api_client.send_processed_job_alert +
job_worker.send_job_alert_to_bot). Synchronous (the delivery worker runs on a
scheduler thread), posts a processed job to the bot's /api/v1/job-alert endpoint.
"""
import base64
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from src.config import Config, logger


def _dt_to_str(v):
    """Serialize a datetime to ISO 8601. Pass-through for anything else."""
    if isinstance(v, datetime):
        return v.isoformat()
    return v


def job_payload(doc: Dict) -> Dict:
    """Map a job document to the bot's job-alert payload.

    `embedding`, `source` and `quality_tier` are included because the bot re-read every job from
    Mongo purely to get them -- one extra round trip per job, so ~901 on a big tick. The vector
    is base64 of the raw BinData bytes; the bot re-attaches the BSON subtype on the other side.
    """
    payload = {
        "id": doc.get("_id"),
        "dedup_key": doc.get("dedup_key"),   # bot uses this for per-user fingerprint dedup
        "title": doc.get("title"),
        "job_url": doc.get("job_url"),
        "company": doc.get("company"),
        "category": doc.get("category"),
        "location": doc.get("location"),
        "job_type": doc.get("job_type"),
        "job_types": doc.get("job_types") or [],
        "experience_required": doc.get("experience_required"),
        # HOW that number was obtained: 'jd' | 'structured' | 'board_label' | 'title' | None.
        # The bot gates delivery on experience, and the gate is only allowed to drop a job
        # when the requirement is grounded -- a JD sentence or a board's structured field.
        # A seniority dropdown or a title guess is one weak signal, and without this the bot
        # cannot tell the two apart and would either drop jobs a user could apply to, or
        # trust every guess.
        "experience_source": doc.get("experience_source"),
        "salary_range": doc.get("salary_range"),
        "job_summary": doc.get("job_summary"),
        "tech_stack_must_have": doc.get("tech_stack_must_have") or [],
        "tech_stack_good_to_have": doc.get("tech_stack_good_to_have") or [],
        "source": doc.get("source"),
        "quality_tier": doc.get("quality_tier"),
        "published_time": _dt_to_str(doc.get("published_time")),
        # HOW MUCH of that time the source stated: "exact" | "hour" | "day" | None. The bot
        # renders a wall clock only for "exact"; on a "day" row the clock is one WE computed by
        # parsing a bare date, and printing it claimed the employer posted at 10:30 AM IST on
        # 62% of Indeed cards. Absent means "day" on the bot side too -- fail toward honesty.
        "published_precision": doc.get("published_precision"),
        "staffing_shell": bool(doc.get("staffing_shell")),
    }
    vec = doc.get("embedding")
    if vec is not None:
        try:
            payload["embedding_b64"] = base64.b64encode(bytes(vec)).decode("ascii")
        except Exception:
            # A job without its vector still matches on experience and location. Losing the
            # whole delivery over an encoding problem would be far worse.
            logger.warning("Could not encode a job vector for delivery", extra={
                "service": "Delivery", "job_id": doc.get("_id")})
    return payload


class BotClient:
    def __init__(self):
        self.url = Config.BOT_SERVICE_URL
        self.key = Config.WORKER_API_KEY

    def post_job_alerts(self, payloads: List[Dict],
                        timeout: int = 60) -> Tuple[bool, Optional[Dict]]:
        """POST a whole batch to `/api/v1/job-alerts`. Returns (ok, response body).

        One request per ingest tick instead of one per job. The saving is not the HTTP round
        trips -- it is that the bot ran ~19 Mongo round trips PER JOB, so a 901-job burst was
        ~17,000 synchronous round trips on its event loop.

        The timeout is longer than the single-job one because a batch legitimately takes longer
        to accept. It is still bounded: the bot returns as soon as the batch is ENQUEUED, not
        when it has been sent, so this should be fast regardless of batch size.
        """
        if not self.url or not payloads:
            return False, None
        try:
            from curl_cffi import requests as creq
            r = creq.post(
                f"{self.url}/api/v1/job-alerts",
                json={"jobs": payloads},
                headers={"Authorization": f"Bearer {self.key}",
                         "User-Agent": "PigeonFeed-Delivery/2.0"},
                timeout=timeout,
            )
            if r.status_code != 200:
                logger.warning("Bot job-alerts non-200", extra={
                    "service": "Delivery", "status_code": r.status_code,
                    "jobs": len(payloads), "body": (r.text or "")[:200]})
                return False, None
            try:
                return True, r.json()
            except Exception:
                return True, None
        except Exception as e:
            logger.warning("Bot job-alerts error", extra={
                "service": "Delivery", "error_type": type(e).__name__,
                "error": str(e)[:150], "jobs": len(payloads)})
            return False, None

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
