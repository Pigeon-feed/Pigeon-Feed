"""Bounded description capability contract for every scheduled job platform.

This is deliberately explicit: adding a source without deciding how occupational evidence is
obtained must fail review/tests instead of silently becoming title-only.
"""
from __future__ import annotations


INLINE = "inline"
SELECTIVE_DETAIL = "selective_detail"
TITLE_ONLY = "title_only"

DESCRIPTION_CAPABILITIES = {
    "lever": INLINE,
    "ashby": INLINE,
    "indeed": INLINE,
    "naukri": INLINE,
    "unstop": INLINE,
    "cutshort": INLINE,
    "wellfound": INLINE,
    "keka": INLINE,
    "zoho": INLINE,
    "greythr": INLINE,
    "internshala": INLINE,
    "trakstar": INLINE,
    "hirebridge": INLINE,
    "greenhouse": SELECTIVE_DETAIL,
    "smartrecruiters": SELECTIVE_DETAIL,
    "workable": SELECTIVE_DETAIL,
    "workday": SELECTIVE_DETAIL,
    "linkedin": SELECTIVE_DETAIL,
    "breezy": SELECTIVE_DETAIL,
    "oracle": SELECTIVE_DETAIL,
    "icims": SELECTIVE_DETAIL,
    "taleo": SELECTIVE_DETAIL,
    "zappyhire": TITLE_ONLY,
}

TITLE_ONLY_REASONS = {
    "zappyhire": "source_has_no_description_endpoint",
}


def description_capability(platform: str) -> str:
    """Return the declared capability; unknown scheduled sources are programming errors."""
    return DESCRIPTION_CAPABILITIES[str(platform).strip().lower()]


def title_only_reason(platform: str) -> str | None:
    value = TITLE_ONLY_REASONS.get(str(platform).strip().lower())
    return value[:96] if value else None


def evidence_metric_platform(source: str | None) -> str:
    """Collapse source/route strings onto the fixed platform vocabulary for metrics."""
    value = str(source or "").strip().lower()
    aliases = {"myworkdayjobs": "workday", "linkedin.com": "linkedin",
               "indeed.com": "indeed", "zohorecruit": "zoho"}
    for needle, platform in aliases.items():
        if needle in value:
            return platform
    for platform in DESCRIPTION_CAPABILITIES:
        if platform in value:
            return platform
    return "other"
