"""Versioned source-listing identity and cheap material-revision fingerprints."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

IDENTITY_VERSION = "source-listing/v1"
FINGERPRINT_VERSION = "listing-summary/v1"
CONTENT_FINGERPRINT_VERSION = "listing-content/v1"
CLUSTER_VERSION = "opening-campaign/v1"
_TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
             "source", "trk", "trackingid", "ref", "refid"}
_IDENTITY_PARAMS = {"jk", "job", "jobid", "gh_jid", "postingid", "requisitionid"}


@dataclass(frozen=True)
class IdentityFacts:
    source_listing_id: str | None
    source_account_id: str | None
    source_listing_key: str | None
    source_listing_ref: str | None
    identity_method: str
    identity_confidence: str
    identity_status: str
    canonical_job_url: str | None
    canonical_apply_url: str | None
    employer_requisition_id: str | None
    delivery_identity: str | None
    identity_contract_version: str = IDENTITY_VERSION

    def payload(self):
        return asdict(self)


def canonicalize_url(url: str) -> str | None:
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc:
        return None
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        low = key.lower()
        if low in _TRACKING and low not in _IDENTITY_PARAMS:
            continue
        query.append((key, value))
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path,
                       urlencode(sorted(query)), ""))


def native_key(source, account, native_id) -> str:
    """The canonical source-listing key without constructing a full RawJob."""
    ref = f"{str(source or '').strip().lower()}:{str(account or '').strip() or '-'}:"
    ref += str(native_id or "").strip()
    return hashlib.sha256(ref.encode("utf-8")).hexdigest()


def derive(raw) -> IdentityFacts:
    source = str(getattr(raw, "source", "") or "").strip().lower()
    account = str(getattr(raw, "source_account_id", "") or "").strip() or None
    native = str(getattr(raw, "source_listing_id", "") or "").strip() or None
    canonical = canonicalize_url(getattr(raw, "url", ""))
    apply_url = canonicalize_url(getattr(raw, "canonical_apply_url", ""))
    requisition = str(getattr(raw, "employer_requisition_id", "") or "").strip() or None
    requires_native = bool(getattr(raw, "identity_required", False))

    if native:
        ref = f"{source}:{account or '-'}:{native}"
        method, confidence, status = "native_id", "high", "resolved"
    elif canonical and not requires_native:
        ref = f"{source}:{account or '-'}:url:{canonical}"
        method, confidence, status = "canonical_url", "medium", "resolved"
    else:
        return IdentityFacts(native, account, None, None, "missing", "none",
                             "identity_unresolved", canonical, apply_url, requisition, None)
    key = (native_key(source, account, native) if native
           else hashlib.sha256(ref.encode("utf-8")).hexdigest())
    return IdentityFacts(native, account, key, ref, method, confidence, status,
                         canonical, apply_url, requisition, f"listing:{key}")


def summary_fingerprint(raw, identity: IdentityFacts, location_payload: dict,
                        freshness_payload: dict) -> str:
    value = {
        "version": FINGERPRINT_VERSION,
        "source_listing_key": identity.source_listing_key,
        "title": " ".join(str(getattr(raw, "title", "") or "").lower().split()),
        "places": [p.get("place_id") for p in location_payload.get("places") or []],
        "work_mode": location_payload.get("work_mode"),
        "remote_scope": location_payload.get("remote_scope"),
        "job_type": str(getattr(raw, "job_type", "") or "").strip().lower(),
        "canonical_apply_url": identity.canonical_apply_url,
        "published": (freshness_payload.get("published_time").isoformat()
                      if freshness_payload.get("published_time") else None),
        "publication_precision": freshness_payload.get("publication_precision"),
    }
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _digest(prefix: str, value: dict) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"{prefix}:{hashlib.sha256(encoded).hexdigest()}"


def cluster_identities(raw, identity: IdentityFacts, location_payload: dict, *,
                       include_content: bool = True) -> dict:
    """Derive only evidence-backed opening/campaign identities.

    This deliberately returns no fuzzy employer-opening ID from company + title. Employer-scoped
    requisition evidence is authoritative. The narrower campaign ID is source-scoped and requires
    substantial exact duties evidence, so a newly minted ID can be held without letting one
    platform's weak evidence suppress another source.
    """
    company = " ".join(str(getattr(raw, "company", "") or "").casefold().split())
    title = " ".join(str(getattr(raw, "title", "") or "").casefold().split())
    evidence = (" ".join(str(getattr(raw, "role_evidence_raw", "") or "").casefold().split())
                if include_content else "")
    content_fingerprint = None
    if len(evidence) >= 120:
        content_fingerprint = _digest("content", {
            "version": CONTENT_FINGERPRINT_VERSION, "evidence": evidence,
        })

    opening_id = None
    if identity.employer_requisition_id and company:
        opening_id = _digest("opening", {
            "version": CLUSTER_VERSION,
            "employer": company,
            "account": identity.source_account_id,
            "requisition": identity.employer_requisition_id.casefold(),
        })

    campaign_episode_id = None
    if identity.source_listing_key and company and title and content_fingerprint:
        campaign_episode_id = _digest("campaign", {
            "version": CLUSTER_VERSION,
            "source": str(getattr(raw, "source", "") or "").casefold(),
            "account": identity.source_account_id,
            "employer": company,
            "title": title,
            "places": sorted(p.get("place_id") for p in location_payload.get("places") or []
                             if p.get("place_id") and p.get("place_id") != "UNRESOLVED"),
            "work_mode": location_payload.get("work_mode"),
            "remote_scope": location_payload.get("remote_scope"),
            "apply": identity.canonical_apply_url,
            "content": content_fingerprint,
        })

    delivery_identity = (opening_id or campaign_episode_id or
                         (f"listing:{identity.source_listing_key}"
                          if identity.source_listing_key else None))
    return {
        "content_fingerprint": content_fingerprint,
        "content_fingerprint_version": CONTENT_FINGERPRINT_VERSION,
        "opening_id": opening_id,
        "campaign_episode_id": campaign_episode_id,
        "cluster_version": CLUSTER_VERSION,
        "delivery_identity": delivery_identity,
    }
