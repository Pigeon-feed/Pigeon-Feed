"""Source-time truth and one persisted delivery boundary.

Downstream code must consume ``deliverable_until`` rather than reinterpreting a provider date.
Exact sources get 24 hours; approved day-precision employer ATS sources get 48 hours from the
start of their public calendar date. Unknown or materially future timestamps fail closed.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
import re
from typing import Optional

POLICY_VERSION = "job-freshness/v1"
FUTURE_TOLERANCE = timedelta(minutes=5)


@dataclass(frozen=True)
class FreshnessPolicy:
    policy_id: str
    precision: str
    max_age_hours: int
    basis: str = "first_published"


@dataclass(frozen=True)
class FreshnessFacts:
    published_time: Optional[datetime]
    source_posted_value: Optional[str]
    publication_precision: str
    publication_provenance: Optional[str]
    freshness_policy: str
    freshness_policy_version: str
    freshness_basis: str
    deliverable_until: Optional[datetime]
    decision: str
    reason: str
    first_published_at: Optional[datetime] = None
    source_activity_at: Optional[datetime] = None
    source_created_at: Optional[datetime] = None
    source_refreshed_at: Optional[datetime] = None

    def payload(self) -> dict:
        return asdict(self)


_EXACT_24 = FreshnessPolicy("exact-24h", "exact", 24)
_DAY_48 = FreshnessPolicy("ats-calendar-day-48h", "day", 48)
_NAUKRI = FreshnessPolicy("naukri-activity-24h", "exact", 24, "source_activity")

# Explicit registry: an unknown source cannot silently become deliverable merely because it
# supplied a datetime-looking value. Source identifiers here are bounded metric-safe values.
POLICIES = {
    "greenhouse.io": _EXACT_24, "lever.co": _EXACT_24, "ashbyhq.com": _EXACT_24,
    "smartrecruiters.com": _EXACT_24, "breezy.hr": _EXACT_24, "keka.com": _EXACT_24,
    "greythr.com": _EXACT_24, "zappyhire.com": _EXACT_24,
    "workable.com": _DAY_48, "zohorecruit.com": _DAY_48, "myworkdayjobs.com": _DAY_48,
    "oraclecloud.com": _DAY_48, "icims.com": _DAY_48, "taleo.net": _DAY_48,
    "trakstar.com": _DAY_48, "hirebridge.com": _DAY_48,
    "internshala.com": _EXACT_24, "unstop.com": _EXACT_24, "cutshort.io": _EXACT_24,
    "linkedin.com": _EXACT_24, "indeed.com": _EXACT_24, "wellfound.com": _EXACT_24,
    "naukri.com": _NAUKRI,
}


def validate_policies():
    for source, policy in POLICIES.items():
        if not source or policy.precision not in {"exact", "day"}:
            raise RuntimeError(f"invalid freshness policy for {source!r}")
        if policy.max_age_hours <= 0 or policy.max_age_hours > 48:
            raise RuntimeError(f"unsafe freshness window for {source!r}")


def _utc(value) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None
                else value.astimezone(timezone.utc))
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None
                else parsed.astimezone(timezone.utc))
    except (TypeError, ValueError):
        return None


def internshala_url_time(url: str, *, now=None) -> Optional[datetime]:
    """Decode only a trailing ten-digit Unix suffix; it is a clock, never an identity."""
    match = re.search(r"(?<!\d)(\d{10})(?:[/?#]?)$", str(url or "").rstrip("/"))
    if not match:
        return None
    try:
        value = datetime.fromtimestamp(int(match.group(1)), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    now = _utc(now) or datetime.now(timezone.utc)
    if value < datetime(2010, 1, 1, tzinfo=timezone.utc) or value > now + FUTURE_TOLERANCE:
        return None
    return value


def evaluate(raw, *, now=None) -> FreshnessFacts:
    now = _utc(now) or datetime.now(timezone.utc)
    source = str(getattr(raw, "source", "") or "").lower()
    policy = POLICIES.get(source)
    precision = str(getattr(raw, "publication_precision", "") or
                    (policy.precision if policy else "unknown")).lower()
    provenance = getattr(raw, "publication_provenance", None)
    created = _utc(getattr(raw, "source_created_at", None))
    refreshed = _utc(getattr(raw, "source_refreshed_at", None))
    # Cutshort is the first two-clock source: its ObjectId creation second is the original
    # listing age, while postedDate may move when an old entity is promoted.  Other sources
    # continue to use their explicit published value.
    value = created if source == "cutshort.io" else getattr(raw, "published", None)
    source_value = getattr(raw, "source_posted_value", None)
    if source == "internshala.com":
        value = internshala_url_time(getattr(raw, "url", ""), now=now)
        provenance = "internshala.url_epoch"
        precision = "exact"
    parsed = _utc(value)

    if policy is None:
        return FreshnessFacts(None, str(source_value) if source_value is not None else None,
                              "unknown", provenance, "unregistered", POLICY_VERSION,
                              "unknown", None, "no_date", "unregistered_source",
                              source_created_at=created, source_refreshed_at=refreshed)
    if precision not in {"exact", "day"} or precision != policy.precision:
        return FreshnessFacts(None, str(source_value) if source_value is not None else None,
                              precision, provenance, policy.policy_id, POLICY_VERSION,
                              policy.basis, None, "no_date", "precision_mismatch",
                              source_created_at=created, source_refreshed_at=refreshed)
    if parsed is None:
        return FreshnessFacts(None, str(source_value) if source_value is not None else None,
                              precision, provenance, policy.policy_id, POLICY_VERSION,
                              policy.basis, None, "no_date", "missing_or_malformed",
                              source_created_at=created, source_refreshed_at=refreshed)
    if parsed > now + FUTURE_TOLERANCE:
        return FreshnessFacts(None, str(source_value) if source_value is not None else None,
                              precision, provenance, policy.policy_id, POLICY_VERSION,
                              policy.basis, None, "no_date", "future",
                              source_created_at=created, source_refreshed_at=refreshed)

    published = (datetime.combine(parsed.date(), time.min, tzinfo=timezone.utc)
                 if precision == "day" else parsed)
    until = published + timedelta(hours=policy.max_age_hours)
    decision = "fresh" if now <= until and now >= published - FUTURE_TOLERANCE else "stale"
    first = None if policy.basis == "source_activity" else published
    activity = published if policy.basis == "source_activity" else None
    return FreshnessFacts(
        published, str(source_value) if source_value is not None else None,
        precision, provenance, policy.policy_id, POLICY_VERSION, policy.basis, until,
        decision, "inside_window" if decision == "fresh" else "outside_window",
        first_published_at=first, source_activity_at=activity,
        source_created_at=created, source_refreshed_at=refreshed,
    )


validate_policies()
