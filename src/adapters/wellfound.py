"""Durable, browserless Wellfound page adapter."""
import time
from typing import List, Optional

from src.adapters.base import RawJob

# WellfoundError kinds that mean the site refused this IP, not that the link failed.
_BLOCK_KINDS = frozenset({"blocked", "rate_limited"})


class WellfoundAdapter:
    name = "wellfound"
    needs_enrichment = False

    def __init__(self, *, claimed_scan_work=None, claim_owner: Optional[str] = None,
                 fetch_only=False, proxy_choice=None):
        self.claimed_scan_work = claimed_scan_work
        self.claim_owner = claim_owner
        self.fetch_only = bool(fetch_only)
        # (label, url) of the phone when WELLFOUND_ROUTE=phone; None = the server IP.
        self.proxy_choice = proxy_choice
        self._pending_seen = []
        self._pending_scan = []
        self.run_outcome = "success"

    def fetch(self) -> List[RawJob]:
        from src.registry import listings, scans, source_catalogs
        from src.sources import wellfound

        if self.claimed_scan_work is None:
            return []
        item = self.claimed_scan_work
        continuation = dict(item.get("continuation") or {})
        target = dict(item, id=item["root_target_id"],
                      page=int(continuation.get("page") or 1),
                      _scan_continuation=continuation,
                      _scan_work_id=item["work_id"])
        if target.get("kind") == "broad":
            target["_known_page_count"] = source_catalogs.wellfound_page_count()
        label, proxy_url = self.proxy_choice or (None, None)
        session = wellfound._session(proxy_url)
        started = time.perf_counter()
        try:
            rows, meta = wellfound.fetch_target(
                session, target, lambda values: listings.filter_new("wellfound", values))
        except wellfound.WellfoundError as exc:
            # Same reporting rule as LinkedIn detail: a refusal is a block for this board
            # only, a dead link is an error, and a page we could not parse still proves the
            # phone works.
            self._report(label, "blocked" if exc.kind in _BLOCK_KINDS else
                         "error" if exc.kind == "transport_failed" else "ok", None)
            scans.retry(item["work_id"], owner=self.claim_owner, outcome=exc.kind,
                        error=str(exc), failure_kind=exc.kind)
            self.run_outcome = "degraded"
            self.run_failure = {"target_id": str(item.get("root_target_id") or "")[:120],
                                "failure_kind": exc.kind, "error_type": type(exc).__name__,
                                "error": str(exc)[:200]}
            return []
        finally:
            session.close()
        self._report(label, "ok", int((time.perf_counter() - started) * 1000))

        if not self.fetch_only:
            self._pending_seen.extend((row["url_hash"], row["url"]) for row in rows
                                      if row.get("url_hash") and row.get("url"))
        self._pending_scan.append((item["work_id"], target.get("kind"), meta))
        return [job for job in (self._to_raw(row, target) for row in rows) if job is not None]

    @staticmethod
    def _report(label, outcome, latency_ms):
        """Tell the proxy pool how the phone did (phone route only)."""
        if not label:
            return
        from src.sources.proxy_pool import get_pool
        get_pool().report(label, outcome, site="wellfound", latency_ms=latency_ms)

    @staticmethod
    def _to_raw(row, target):
        title = str(row.get("title") or "").strip()
        url = str(row.get("url") or "").strip()
        company = str(row.get("company") or "").strip()
        if not title or not url or not company:
            return None
        accepted = row.get("accepted_remote_locations") or []
        return RawJob(
            title=title, url=url, company=company,
            location=row.get("location"), job_type=row.get("job_type"),
            published=row.get("published"), experience=row.get("experience"),
            experience_raw=row.get("experience_raw") or row.get("experience"),
            experience_source=(row.get("experience_source") or
                               ("structured_numeric" if row.get("experience") else None)),
            source="wellfound.com", source_tag="wellfound:apollo",
            role_evidence_raw=str(row.get("role_evidence_raw") or "")[:8000],
            role_evidence_kind="description",
            role_evidence_source=row.get("role_evidence_source"),
            raw_title=title, raw_location=row.get("location"), location_source="source",
            structured_places=row.get("structured_places"),
            work_mode=row.get("work_mode"), remote_scope=row.get("remote_scope"),
            allowed_country_codes=("IN",) if any("india" in str(v).lower() for v in accepted)
                                  else (),
            india_context=False,
            source_listing_id=str(row.get("id")), source_account_id="wellfound",
            identity_required=True, canonical_apply_url=url,
            source_posted_value=(str(row.get("source_posted_value"))
                                 if row.get("source_posted_value") is not None else None),
            publication_precision=row.get("publication_precision") or "unknown",
            publication_provenance="wellfound.liveStartAt",
            retrieval_target_id=target.get("id"), retrieval_query=target.get("slug"),
            retrieval_query_kind=target.get("query_kind"),
            retrieval_vocabulary_version=target.get("vocabulary_version"),
        )

    def commit(self, stats=None):
        from src.registry import listings, scans, source_catalogs
        try:
            if self._pending_seen:
                listings.mark_seen("wellfound", self._pending_seen)
            for work_id, kind, meta in self._pending_scan:
                completed = scans.complete(
                    work_id, owner=self.claim_owner,
                    rows_seen=meta.get("rows_seen", 0), new_rows=meta.get("new_rows", 0),
                    next_continuation=meta.get("next_continuation"),
                    terminal_reason=meta.get("terminal_reason"),
                )
                if (completed and kind == "broad" and
                        meta.get("next_continuation") is None):
                    source_catalogs.note_wellfound_complete_page_count(
                        meta.get("reported_page_count"))
        finally:
            self._pending_seen = []
            self._pending_scan = []
