"""Source-time truth and one persisted delivery boundary.

Downstream code must consume ``deliverable_until`` rather than reinterpreting a provider date.
LinkedIn, Indeed and Naukri get the high-traffic 12-hour window; the other exact/hour sources
get 24 hours and ATS-style day-precision sources get 48 hours from the start of their public
calendar date. Unknown or materially future timestamps fail closed.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
import re
from typing import Optional

POLICY_VERSION = "job-freshness/v3"
FUTURE_TOLERANCE = timedelta(minutes=5)
HIGH_TRAFFIC_SOURCES = frozenset({"linkedin.com", "indeed.com", "naukri.com"})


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
_HOUR_24 = FreshnessPolicy("relative-hour-24h", "hour", 24)
_EXACT_12 = FreshnessPolicy("high-traffic-exact-12h", "exact", 12)
_HOUR_12 = FreshnessPolicy("high-traffic-relative-hour-12h", "hour", 12)
_DAY_12 = FreshnessPolicy("high-traffic-calendar-day-12h", "day", 12)
_DAY_48 = FreshnessPolicy("calendar-day-48h", "day", 48)
_NAUKRI = FreshnessPolicy("naukri-activity-12h", "exact", 12, "source_activity")
_CUTSHORT = FreshnessPolicy("cutshort-created-24h", "exact", 24, "source_created")

# Explicit registry: an unknown source cannot silently become deliverable merely because it
# supplied a datetime-looking value. Source identifiers here are bounded metric-safe values.
POLICIES = {
    "greenhouse.io": _EXACT_24, "lever.co": _EXACT_24, "ashbyhq.com": _EXACT_24,
    "smartrecruiters.com": _EXACT_24, "breezy.hr": _EXACT_24, "keka.com": _EXACT_24,
    "greythr.com": _EXACT_24, "zappyhire.com": _EXACT_24,
    "workable.com": _DAY_48, "zohorecruit.com": _DAY_48, "myworkdayjobs.com": _DAY_48,
    "oraclecloud.com": _DAY_48, "icims.com": _DAY_48, "taleo.net": _DAY_48,
    "trakstar.com": _DAY_48, "hirebridge.com": _DAY_48,
    "internshala.com": _EXACT_24, "unstop.com": _EXACT_24, "cutshort.io": _CUTSHORT,
    "linkedin.com": _EXACT_12, "indeed.com": _EXACT_12, "wellfound.com": _EXACT_24,
    "naukri.com": _NAUKRI,
}

# A source can offer different precision on different rows. The adapter supplies the observed
# value; the registry only approves the window for that source/precision combination. The
# native creation/activity clocks below never acquire a calendar-day fallback.
_VARIABLE_DAY_SOURCES = {
    "greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "breezy.hr",
    "keka.com", "greythr.com", "zappyhire.com", "indeed.com", "wellfound.com",
    "unstop.com",
}
PRECISION_POLICIES = {
    source: {"exact": policy, **({"day": _DAY_48} if source in _VARIABLE_DAY_SOURCES else {})}
    if policy.precision == "exact" else {"day": policy}
    for source, policy in POLICIES.items()
}
PRECISION_POLICIES["indeed.com"]["day"] = _DAY_12
PRECISION_POLICIES["linkedin.com"].update(hour=_HOUR_12, day=_DAY_12)
PRECISION_POLICIES["unstop.com"]["hour"] = _HOUR_24


def delivery_compatibility_branches(now, legacy_cutoff):
    """Mongo freshness branches while the short-lived v2/legacy rows drain.

    Version 3 rows use their persisted boundary exclusively. Older high-traffic rows were
    written with a 24/48-hour boundary, so they are clamped here rather than retaining the
    superseded window until Mongo's two-day job TTL removes them. This compatibility rule can
    disappear after no pre-v3 jobs remain; it does not alter or rewrite stored source truth.
    """
    now = _utc(now) or datetime.now(timezone.utc)
    legacy_cutoff = _utc(legacy_cutoff) or now - timedelta(hours=24)
    high_traffic = sorted(HIGH_TRAFFIC_SOURCES)
    old_version = {"$ne": POLICY_VERSION}
    return [
        {"freshness_policy_version": POLICY_VERSION,
         "deliverable_until": {"$gte": now},
         "published_time": {"$lte": now + FUTURE_TOLERANCE}},
        {"freshness_policy_version": {"$exists": True, "$ne": POLICY_VERSION},
         "source": {"$nin": high_traffic},
         "deliverable_until": {"$gte": now},
         "published_time": {"$lte": now + FUTURE_TOLERANCE}},
        {"freshness_policy_version": old_version,
         "source": {"$in": high_traffic},
         "publication_precision": {"$ne": "hour"},
         "published_time": {"$gte": now - timedelta(hours=12),
                            "$lte": now + FUTURE_TOLERANCE}},
        {"freshness_policy_version": old_version,
         "source": "linkedin.com", "publication_precision": "hour",
         "published_time": {"$gte": now - timedelta(hours=11),
                            "$lte": now + FUTURE_TOLERANCE}},
        {"freshness_policy_version": {"$exists": False},
         "source": {"$nin": high_traffic},
         "published_time": {"$gte": legacy_cutoff,
                            "$lte": now + FUTURE_TOLERANCE}},
    ]


def validate_policies():
    for source, variants in PRECISION_POLICIES.items():
        for precision, policy in variants.items():
            if not source or precision != policy.precision or precision not in {"exact", "hour", "day"}:
                raise RuntimeError(f"invalid freshness policy for {source!r}")
            if policy.max_age_hours <= 0 or policy.max_age_hours > 48:
                raise RuntimeError(f"unsafe freshness window for {source!r}")


_DATE_ONLY = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}$")
_RELATIVE_HOUR = re.compile(r"\b(?:minutes?|mins?|hours?|seconds?|just now)\b", re.I)
_RELATIVE_DAY = re.compile(r"\b(?:today|yesterday|days?|weeks?|months?|years?)\b", re.I)


def precision_from_source_value(value) -> str:
    """Classify the source value before date parsing erases its original granularity."""
    if value is None or value == "":
        return "unknown"
    if isinstance(value, datetime):
        return "exact"
    if isinstance(value, date):
        return "day"
    if isinstance(value, (int, float)):
        return "exact"
    text = str(value).strip()
    if _DATE_ONLY.fullmatch(text):
        return "day"
    if _RELATIVE_HOUR.search(text):
        return "hour"
    if _RELATIVE_DAY.search(text):
        return "day"
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return "exact"
    if re.search(r"\d{1,2}:\d{2}", text):
        return "exact"
    return "unknown"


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
    default_policy = POLICIES.get(source)
    precision = str(getattr(raw, "publication_precision", "") or
                    (default_policy.precision if default_policy else "unknown")).lower()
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
    policy = PRECISION_POLICIES.get(source, {}).get(precision)
    parsed = _utc(value)

    if default_policy is None:
        return FreshnessFacts(None, str(source_value) if source_value is not None else None,
                              "unknown", provenance, "unregistered", POLICY_VERSION,
                              "unknown", None, "no_date", "unregistered_source",
                              source_created_at=created, source_refreshed_at=refreshed)
    if policy is None:
        return FreshnessFacts(None, str(source_value) if source_value is not None else None,
                              precision, provenance, "unapproved_precision", POLICY_VERSION,
                              default_policy.basis, None, "no_date", "precision_mismatch",
                              source_created_at=created, source_refreshed_at=refreshed)
    if parsed is None:
        return FreshnessFacts(None, str(source_value) if source_value is not None else None,
                              precision, provenance, policy.policy_id, POLICY_VERSION,
                              policy.basis, None, "no_date", "missing_or_malformed",
                              source_created_at=created, source_refreshed_at=refreshed)
    published = (datetime.combine(parsed.date(), time.min, tzinfo=timezone.utc)
                 if precision == "day" else parsed)
    if published > now + FUTURE_TOLERANCE:
        return FreshnessFacts(None, str(source_value) if source_value is not None else None,
                              precision, provenance, policy.policy_id, POLICY_VERSION,
                              policy.basis, None, "no_date", "future",
                              source_created_at=created, source_refreshed_at=refreshed)

    # A relative hour can mean any instant in that hour. End delivery at the earliest
    # possible boundary, rather than granting up to one unproven extra hour.
    uncertainty = timedelta(hours=1) if precision == "hour" else timedelta(0)
    until = published + timedelta(hours=policy.max_age_hours) - uncertainty
    decision = "fresh" if now <= until and now >= published - FUTURE_TOLERANCE else "stale"
    first = published if policy.basis == "first_published" else None
    activity = published if policy.basis == "source_activity" else None
    return FreshnessFacts(
        published, str(source_value) if source_value is not None else None,
        precision, provenance, policy.policy_id, POLICY_VERSION, policy.basis, until,
        decision, "inside_window" if decision == "fresh" else "outside_window",
        first_published_at=first, source_activity_at=activity,
        source_created_at=created, source_refreshed_at=refreshed,
    )


validate_policies()
