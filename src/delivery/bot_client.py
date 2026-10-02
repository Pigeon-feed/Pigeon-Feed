"""Single consolidated feed->bot client for the delivery worker.

Replaces the two divergent paths (notifier/bot_api_client.send_processed_job_alert +
job_worker.send_job_alert_to_bot). Synchronous (the delivery worker runs on a
scheduler thread), posts a processed job to the bot's /api/v1/job-alert endpoint.
"""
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

    The bounded responsibility evidence is included so the bot can build one cached, target-free
    occupation card before comparing it with user intents.
    """
    payload = {
        "id": doc.get("_id"),
        "dedup_key": doc.get("dedup_key"),   # bot uses this for per-user fingerprint dedup
        "delivery_identity": doc.get("delivery_identity"),
        "delivery_identity_version": doc.get("delivery_identity_version"),
        "opening_id": doc.get("opening_id"),
        "campaign_episode_id": doc.get("campaign_episode_id"),
        "content_fingerprint": doc.get("content_fingerprint"),
        "identity_contract_version": doc.get("identity_contract_version"),
        "source_listing_id": doc.get("source_listing_id"),
        "source_account_id": doc.get("source_account_id"),
        "source_listing_key": doc.get("source_listing_key"),
        "identity_method": doc.get("identity_method"),
        "identity_confidence": doc.get("identity_confidence"),
        "canonical_job_url": doc.get("canonical_job_url"),
        "title": doc.get("title"),
        "job_url": doc.get("job_url"),
        "company": doc.get("company"),
        "location": doc.get("location"),
        "location_contract_version": doc.get("location_contract_version"),
        "raw_location": doc.get("raw_location"),
        "places": doc.get("places") or [],
        "work_mode": doc.get("work_mode"),
        "remote_scope": doc.get("remote_scope"),
        "allowed_country_codes": doc.get("allowed_country_codes") or [],
        "location_scope": doc.get("location_scope"),
        "india_eligibility": doc.get("india_eligibility"),
        "india_eligibility_reason": doc.get("india_eligibility_reason"),
        "location_resolution": doc.get("location_resolution"),
        "location_source": doc.get("location_source"),
        "job_type": doc.get("job_type"),
        "job_types": doc.get("job_types") or [],
        "job_type_raw": doc.get("job_type_raw"),
        "job_type_source": doc.get("job_type_source"),
        "job_type_confidence": doc.get("job_type_confidence"),
        "experience_required": doc.get("experience_required"),
        # HOW that number was obtained: 'jd' | 'structured' | 'board_label' | 'title' | None.
        # The bot gates delivery on experience, and the gate is only allowed to drop a job
        # when the requirement is grounded -- a JD sentence or a board's structured field.
        # A seniority dropdown or a title guess is one weak signal, and without this the bot
        # cannot tell the two apart and would either drop jobs a user could apply to, or
        # trust every guess.
        "experience_source": doc.get("experience_source"),
        "experience_checked": bool(doc.get("experience_checked")),
        "experience_raw": doc.get("experience_raw"),
        "experience_min": doc.get("experience_min"),
        "experience_max": doc.get("experience_max"),
        "experience_semantic": doc.get("experience_semantic"),
        "experience_provenance": doc.get("experience_provenance"),
        "experience_explicit_zero": doc.get("experience_explicit_zero"),
        "experience_conflict": doc.get("experience_conflict"),
        "experience_maximum_hard": doc.get("experience_maximum_hard"),
        "experience_display": doc.get("experience_display"),
        "salary_range": doc.get("salary_range"),
        "job_summary": doc.get("job_summary"),
        "tech_stack_must_have": doc.get("tech_stack_must_have") or [],
        "tech_stack_good_to_have": doc.get("tech_stack_good_to_have") or [],
        "source": doc.get("source"),
        "quality_tier": doc.get("quality_tier"),
        "published_time": _dt_to_str(doc.get("published_time")),
        "first_published_at": _dt_to_str(doc.get("first_published_at")),
        "source_activity_at": _dt_to_str(doc.get("source_activity_at")),
        "source_posted_value": doc.get("source_posted_value"),
        "publication_precision": doc.get("publication_precision"),
        "publication_provenance": doc.get("publication_provenance"),
        "freshness_policy": doc.get("freshness_policy"),
        "freshness_policy_version": doc.get("freshness_policy_version"),
        "freshness_basis": doc.get("freshness_basis"),
        "deliverable_until": _dt_to_str(doc.get("deliverable_until")),
        "staffing_shell": bool(doc.get("staffing_shell")),
        "retrieval_target_id": doc.get("retrieval_target_id"),
        "retrieval_query": doc.get("retrieval_query"),
        "retrieval_query_kind": doc.get("retrieval_query_kind"),
        "retrieval_vocabulary_version": doc.get("retrieval_vocabulary_version"),
        "retrieval_role_id": doc.get("retrieval_role_id"),
        "role_evidence_text": doc.get("role_evidence_text"),
        "role_evidence_units": doc.get("role_evidence_units") or [],
        "role_evidence_status": doc.get("role_evidence_status"),
        "role_evidence_route": doc.get("role_evidence_route"),
        "role_evidence_hash": doc.get("role_evidence_hash"),
        "role_evidence_version": doc.get("role_evidence_version"),
        "role_evidence_unavailable_reason": doc.get("role_evidence_unavailable_reason"),
    }
    # This is a sub-millisecond local optimization. Missing/corrupt/locked SQLite must never
    # block intake, so lookup_envelope is deliberately fail-open.
    try:
        from src.database.occupation_card_library import lookup_envelope
        envelope = lookup_envelope(doc)
        if envelope is not None:
            payload["occupation_card_envelope"] = envelope
    except Exception:
        logger.exception("Occupation-card envelope lookup failed open", extra={
            "event": "occupation_library_lookup_failed", "service": "Delivery"})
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
