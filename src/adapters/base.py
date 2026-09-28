"""Source-adapter contract for the jobs backbone.

An adapter's ONLY job is to fetch: `fetch() -> list[RawJob]`. No DB writes, no
classify/ghost/dedup, no bot push -- all of that is the ingest pipeline's job
(Stage D). This keeps sources swappable: turning one off can't touch the others.

Date normalization IS the adapter's responsibility (each source has its own date
format), so RawJob.published is always a real datetime or None -- never a now()
guess (that would break the freshness gate + ghost-age signal downstream).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable


@dataclass
class RawJob:
    """A job as a source produced it, before the pipeline classifies/ghost-filters/
    dedups/writes it."""
    title: str
    url: str
    company: str = ""
    location: Optional[str] = None
    job_type: Optional[str] = None
    published: Optional[datetime] = None   # real posted date, or None if unknown
    experience: Optional[str] = None
    experience_raw: Optional[str] = None
    source: str = ""        # job domain, e.g. "greenhouse.io", "naukri.com"
    source_tag: str = ""    # provenance, e.g. "ats:greenhouse", "jobspy:indeed:India"
    extra: str = ""         # extra text (description/dept) to strengthen classification
    # Role-neutral source evidence for the open-vocabulary matcher.  This is deliberately
    # separate from `extra`: `extra` is a short legacy hygiene signal, while this field may
    # carry enough of a source JD for the pipeline to select a bounded duties excerpt.
    role_evidence_raw: str = ""
    role_evidence_kind: str = "description"  # description | structured_role_signal
    role_evidence_source: Optional[str] = None
    role_evidence_pending: bool = False
    role_evidence_unavailable_reason: Optional[str] = None
    # WHERE `experience` came from, so a stored number can be traced back to its evidence:
    #   "jd"          read out of the job description text
    #   "structured"  a numeric range the board publishes (Naukri's minimum/maximumExperience)
    #   "board_label" a coarse seniority tier (LinkedIn/SmartRecruiters "Associate", "Director")
    #   None          the adapter had nothing; the pipeline may fall back to the TITLE, and
    #                 to_schema records that as "title"
    # Added 2026-08-27: 16% of the live corpus carried a number inferred from one word in the
    # title, and re-fetching those descriptions showed the guess agreeing 0 times out of 72.
    # Without this field there is no way to tell such a row from one the JD actually stated.
    experience_source: Optional[str] = None
    # True only when a source description/detail was successfully read. It may still state no
    # numeric requirement; that is a checked unknown, not a fetch failure.
    experience_checked: bool = False
    # True when this row NEEDED its job description to place the experience and could not
    # get it -- a slow or benched proxy, a refused detail request. Without this the row is
    # written with an unknown experience, the scorer reads unknown as MATCH-ALL, and it is
    # sent to freshers and seniors alike. Nothing ever revisits it, because the structured
    # sources set needs_enrichment=False. The flag is what lets a later sweep finish the job.
    detail_pending: bool = False
    # Discovery provenance. These explain how the job was found; matching must never treat them
    # as the job's semantic label.
    raw_title: Optional[str] = None
    raw_location: Optional[str] = None
    location_source: Optional[str] = None
    retrieval_target_id: Optional[str] = None
    retrieval_query: Optional[str] = None
    retrieval_query_kind: Optional[str] = None
    retrieval_vocabulary_version: Optional[str] = None
    retrieval_role_id: Optional[str] = None
    # A06: exact, structured geography. Retrieval scope never belongs here.
    structured_places: Optional[List[Dict[str, Any]]] = None
    work_mode: Optional[str] = None
    remote_scope: Optional[str] = None
    allowed_country_codes: Optional[List[str]] = None
    india_context: bool = False
    # A07: source identity is independent of title/location/description edits.
    source_listing_id: Optional[str] = None
    source_account_id: Optional[str] = None
    identity_required: bool = False
    canonical_apply_url: Optional[str] = None
    employer_requisition_id: Optional[str] = None
    # A18-A21: source clock semantics, carried without downstream reinterpretation.
    source_posted_value: Optional[str] = None
    publication_precision: Optional[str] = None
    publication_provenance: Optional[str] = None
    source_activity_version: Optional[str] = None
    # Providers may expose more than one truthful clock.  Keep them distinct: the original
    # source entity creation controls age, while a later refresh/promotion is audit evidence
    # and must never launder an old opening back into the delivery window.
    source_created_at: Optional[datetime] = None
    source_refreshed_at: Optional[datetime] = None


@runtime_checkable
class SourceAdapter(Protocol):
    """Structural type every source adapter satisfies."""
    name: str               # stable id, e.g. "jobspy", "naukri", "ats"
    needs_enrichment: bool  # False = structured (lands processed); True = RSS (pending)
    # True when `RawJob.extra` is free job-description PROSE rather than a structured field
    # (a work-function, a skills list). The classifier trusts the two very differently -- see

    def fetch(self) -> List[RawJob]:
        ...


def failure_context(results) -> Dict[str, Any]:
    """Bounded log fields for the first failed or partial board result of one unit.

    A degraded unit used to be counted as an error with no cause anywhere in the logs.  These
    fields go to log lines and durable retry rows only -- never to metric labels, because a
    target id is unbounded (guardrail #5).
    """
    failed = [r for r in results or () if r.get("outcome") in {"failed", "partial"}]
    if not failed:
        return {}
    first = failed[0]
    board = first.get("board") or {}
    return {
        "target_id": str(board.get("id") or "")[:120],
        "failure_kind": first.get("failure_kind") or "transient",
        "http_status": first.get("http_status"),
        "error_type": first.get("error_type"),
        "error": str(first.get("error") or "")[:200] or None,
        "failed_targets": len(failed),
    }


def describe_failure(context: Dict[str, Any]) -> str:
    """One short line such as ``rate_limited http=429`` or ``transient ReadTimeout: ...``."""
    parts = [str(context.get("failure_kind") or "transient")]
    if context.get("http_status") is not None:
        parts.append(f"http={context['http_status']}")
    if context.get("error_type"):
        detail = str(context["error_type"])
        if context.get("error"):
            detail += f": {context['error']}"
        parts.append(detail)
    elif context.get("error"):
        parts.append(str(context["error"]))
    return " ".join(parts)[:300]
