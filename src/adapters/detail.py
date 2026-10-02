"""One durable listing-detail debt as a dispatcher work unit."""
import time
from datetime import datetime, timezone
from typing import Optional

from src.adapters.base import RawJob
from src.pipeline.freshness import (evaluate as evaluate_freshness,
                                    precision_from_source_value)
from src.registry import detail_work


class DetailAdapter:
    name = "detail"
    needs_enrichment = False
    applies_gate = True

    def __init__(self, provider: str, *, claimed_work=None, proxy_choice=None):
        if provider not in {"ats", "workday", "linkedin"}:
            raise ValueError(f"unsupported detail provider: {provider}")
        self.provider = provider
        self.claimed_work = claimed_work
        self.proxy_choice = proxy_choice
        self.work = None
        self._terminal_state = None
        self.run_outcome = "success"
        self.run_failure = {}
        self._target_id = ""

    def fetch(self):
        claimed = ([self.claimed_work] if self.claimed_work is not None
                   else detail_work.claim(self.provider, 1))
        if not claimed:
            return []
        self.work = claimed[0]
        self._target_id = str(self.work.get("work_key") or "")[:16]
        try:
            if self.provider == "ats":
                return self._fetch_ats()
            if self.provider == "workday":
                return self._fetch_workday()
            return self._fetch_linkedin()
        except Exception as exc:
            state = detail_work.retry(self.work["work_key"], error=type(exc).__name__)
            if self.provider == "linkedin" and state == "freshness_expired":
                self._settle_linkedin_seen(self.work.get("payload") or {})
            self.work = None
            self._degrade("exception", exc)
            return []

    def _fetch_ats(self):
        from src.sources.ats import _epoch_or_iso, fetch_ats_detail

        payload = self.work["payload"]
        boundary = _epoch_or_iso(payload.get("deliverable_until"))
        if boundary is not None and datetime.now(timezone.utc) > boundary:
            detail_work.settle(self.work["work_key"], "freshness_expired")
            self.work = None
            return []
        update, status = fetch_ats_detail(payload.get("detail_spec") or {})
        if status == "retry":
            detail_work.retry(self.work["work_key"], error="detail_fetch_failed")
            self.work = None
            self._degrade("detail_fetch_failed")
            return []
        if status == "permanent":
            detail_work.settle(self.work["work_key"], "permanent_failure")
            self.work = None
            return []

        job = dict(payload.get("job") or {})
        job.update(update or {})
        board = payload.get("board") or {}
        title = str(job.get("title") or "").strip()
        url = str(job.get("url") or "").strip()
        if not title or not url:
            self._terminal_state = "complete_empty"
            return []
        code = str(board.get("id") or "").split(":", 1)[0]
        from src.sources.ats import ATS_SOURCE
        posted_value = job.get("source_posted_value")
        precision = job.get("publication_precision")
        if not precision and posted_value is not None:
            precision = precision_from_source_value(posted_value)
        raw = RawJob(
            title=title, url=url, company=payload.get("company") or board.get("company_name") or "",
            location=str(job.get("location") or ""), job_type=job.get("job_type"),
            published=_epoch_or_iso(job.get("published")), experience=job.get("experience"),
            experience_raw=job.get("experience_raw") or job.get("experience"),
            experience_source=job.get("experience_source"),
            source=ATS_SOURCE.get(code, code), source_tag=board.get("board_url") or f"ats:{code}",
            role_evidence_raw=str(job.get("role_evidence_raw") or "")[:8000],
            role_evidence_source=job.get("role_evidence_source"), raw_title=title,
            experience_checked=True,
            raw_location=str(job.get("location") or ""), location_source="source",
            structured_places=job.get("structured_places"), work_mode=job.get("work_mode"),
            remote_scope=job.get("remote_scope"), allowed_country_codes=job.get("allowed_country_codes"),
            india_context=bool(job.get("india_context")),
            source_listing_id=str(job.get("id")) if job.get("id") is not None else None,
            source_account_id=f"{code}:{board.get('slug', '')}", identity_required=True,
            canonical_apply_url=job.get("canonical_apply_url"),
            employer_requisition_id=job.get("employer_requisition_id"),
            source_posted_value=(str(job.get("source_posted_value"))
                                 if job.get("source_posted_value") is not None else None),
            publication_precision=precision,
            publication_provenance=job.get("publication_provenance"),
            retrieval_target_id=str(board.get("id") or ""), retrieval_query=board.get("slug"),
            retrieval_query_kind="board_feed", retrieval_vocabulary_version="ats-board-catalog/v1",
        )
        self._terminal_state = ("complete_with_experience"
                                if raw.experience_source == "jd_numeric"
                                else "complete_checked_unstated")
        return [raw]

    def _fetch_workday(self):
        from src.adapters.workday import _thread_session
        from src.sources.ats import _epoch_or_iso
        from src.sources.workday import fetch_workday_jd_detail

        payload = self.work["payload"]
        boundary = _epoch_or_iso(payload.get("deliverable_until"))
        if boundary is not None and datetime.now(timezone.utc) > boundary:
            detail_work.settle(self.work["work_key"], "freshness_expired")
            self.work = None
            return []
        spec = payload.get("detail_spec") or {}
        detail = fetch_workday_jd_detail(
            _thread_session(), spec.get("host"), spec.get("tenant"), spec.get("site"),
            spec.get("external_path"),
        )
        if not detail:
            detail_work.retry(self.work["work_key"], error="detail_fetch_failed")
            self.work = None
            self._degrade("detail_fetch_failed")
            return []
        published = _epoch_or_iso(detail.get("published"))
        if published is None:
            self._terminal_state = "complete_empty"
            return []
        job = dict(payload.get("job") or {})
        job.update(detail)
        board = payload.get("board") or {}
        loc = str(job.get("loc") or "")
        raw = RawJob(
            title=job.get("title") or "", url=job.get("url") or "",
            company=board.get("company_name", ""), location=loc, job_type=None,
            published=published, experience=job.get("experience"),
            experience_raw=job.get("experience_raw") or job.get("experience"),
            experience_source=job.get("experience_source"), experience_checked=True,
            source="myworkdayjobs.com",
            source_tag=board.get("host", "workday"),
            role_evidence_raw=str(job.get("role_evidence_raw") or "")[:8000],
            role_evidence_source=job.get("role_evidence_source"), raw_title=job.get("title") or "",
            raw_location=loc, location_source="source", structured_places=job.get("structured_places"),
            work_mode=job.get("work_mode"), source_listing_id=job.get("_externalPath") or None,
            source_account_id=f"{board.get('host')}:{board.get('tenant')}:{board.get('site')}",
            identity_required=True, source_posted_value=str(job.get("source_posted_value") or "") or None,
            publication_precision="day",
            publication_provenance="workday.jobPostingInfo.startDate",
            retrieval_target_id=str(board.get("id") or ""), retrieval_query="India",
            retrieval_query_kind="board_feed",
            retrieval_vocabulary_version="workday-board-catalog/v1",
        )
        self._terminal_state = ("complete_with_experience"
                                if raw.experience_source == "jd_numeric"
                                else "complete_checked_unstated")
        return [raw]

    def _fetch_linkedin(self):
        from src.adapters.jobspy import JobSpyAdapter
        from src.sources.ats import _epoch_or_iso
        from src.sources.proxy_pool import get_pool
        from src.sources.linkedin import fetch_detail

        payload = self.work["payload"]
        boundary = _epoch_or_iso(payload.get("deliverable_until"))
        if boundary is None:
            preliminary = JobSpyAdapter()._to_raw(
                dict(payload.get("job") or {}), payload.get("target") or {})
            facts = evaluate_freshness(preliminary) if preliminary is not None else None
            boundary = facts.deliverable_until if facts and facts.decision == "fresh" else None
        if boundary is None or datetime.now(timezone.utc) > boundary:
            detail_work.settle(self.work["work_key"], "freshness_expired")
            self._settle_linkedin_seen(payload)
            self.work = None
            return []
        started = time.perf_counter()
        row, status = fetch_detail(
            dict(payload.get("job") or {}),
            proxy_url=(self.proxy_choice or (None, None))[1],
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        label = (self.proxy_choice or (None, None))[0]
        if label:
            # latency feeds the per-phone average that paces the phone (phone_rates.py);
            # the pool counts it only for an ok outcome.
            get_pool().report(label, "blocked" if status.startswith("blocked_") else
                              "ok" if status in {"complete", "schema_failure", "gone"}
                              else "error",
                              site="linkedin", latency_ms=latency_ms)
        if status.startswith("retry_") or status.startswith("blocked_"):
            state = detail_work.retry(self.work["work_key"], error=status)
            if state == "freshness_expired":
                self._settle_linkedin_seen(payload)
            self.work = None
            self._degrade(status)
            return []
        if status == "schema_failure":
            from src import metrics
            metrics.detail_work_transitions.labels("linkedin", "schema_failure").inc()
            state = detail_work.retry(self.work["work_key"], error=status)
            if state == "freshness_expired":
                self._settle_linkedin_seen(payload)
            self.work = None
            self._degrade(status)
            return []
        if status == "gone":
            detail_work.settle(self.work["work_key"], "posting_gone")
            self._settle_linkedin_seen(payload)
            self.work = None
            return []
        if not row:
            state = detail_work.retry(self.work["work_key"], error="empty_detail_result")
            if state == "freshness_expired":
                self._settle_linkedin_seen(payload)
            self.work = None
            self._degrade("empty_detail_result")
            return []
        target = payload.get("target") or {}
        raw = JobSpyAdapter()._to_raw(row, target)
        if raw is None:
            from src import metrics
            metrics.detail_work_transitions.labels("linkedin", "schema_failure").inc()
            state = detail_work.retry(self.work["work_key"], error="raw_schema_invalid")
            if state == "freshness_expired":
                self._settle_linkedin_seen(payload)
            self.work = None
            self._degrade("raw_schema_invalid")
            return []
        raw.experience_checked = True
        self._terminal_state = ("complete_with_experience"
                                if raw.experience_source == "jd_numeric"
                                else "complete_checked_unstated")
        self._linkedin_seen = (row.get("url_hash"), row.get("url"))
        return [raw]

    def _degrade(self, failure_kind, exc=None):
        """Mark the unit degraded and keep its cause for the dispatcher's WARNING line."""
        self.run_outcome = "degraded"
        self.run_failure = {
            "target_id": getattr(self, "_target_id", ""),
            "failure_kind": str(failure_kind)[:80],
            "error_type": type(exc).__name__ if exc is not None else None,
            "error": str(exc)[:200] if exc is not None else None,
        }

    @staticmethod
    def _settle_linkedin_seen(payload):
        """A terminal detail debt must not be rediscovered on every root scan."""
        from src.registry import listings
        row = payload.get("job") or {}
        if row.get("url_hash") and row.get("url"):
            listings.mark_seen("jobspy", [(row["url_hash"], row["url"])])

    def commit(self, stats=None):
        if self.work is not None and self._terminal_state:
            detail_work.settle(self.work["work_key"], self._terminal_state)
            if self.provider == "linkedin" and getattr(self, "_linkedin_seen", None):
                from src.registry import listings
                listings.mark_seen("jobspy", [self._linkedin_seen])
        self.work = None

    def fail_ingestion(self, error):
        """Keep successfully fetched evidence durable when downstream ingestion fails.

        The lease is retried instead of merely released, making the ingestion failure visible
        and preventing a hot loop. A replay that wrote Mongo before crashing is harmless: the
        idempotent pipeline observes the unchanged listing and this adapter then settles once.
        """
        if self.work is None:
            return False
        from src import metrics
        metrics.detail_work_transitions.labels(self.provider, "ingestion_failure").inc()
        detail_work.retry(
            self.work["work_key"], error=f"ingestion:{type(error).__name__}")
        self.work = None
        self._degrade(f"ingestion:{type(error).__name__}")
        return True
