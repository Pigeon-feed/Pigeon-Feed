"""Source-trust label (quality_tier).

Assigns each job a `quality_tier` from its SOURCE only:
  - verified_ats : straight from a company ATS (greenhouse/lever/ashby/workday/...) —
                   "verified by construction" (the posting IS the live req).
  - likely_real  : everything else (aggregators / native platforms).

The brittle ghost heuristics + repost demotion that used to live here are gone
(see .plan/specs/2026-07-13-quality-filtering-framework.md §9.5): scams are the only hard drop
(ghost.hard_reject), repost/age-laundering is the gap-aware seen_jobs ledger, and the per-user
quality bar is the bot's source_bar. Pure, no network.
"""

# Company-ATS vendors: a job sourced directly from one of these is applyable "by
# construction" (the posting IS the company's live req).
_ATS_TOKENS = (
    "greenhouse", "lever.co", "ashby", "workable", "smartrecruiters", "keka",
    "zohorecruit", "greythr", "breezy", "freshteam", "oracle", "icims", "avature",
    "workday", "myworkdayjobs", "zappyhire",
    # Added 2026-08-29 with the fetchers for these platforms. "oracle" and "icims" were
    # already here, anticipating them; the domains they actually arrive under are
    # oraclecloud.com and icims.com, both of which the existing tokens match as substrings.
    "trakstar", "recruiterbox", "successfactors", "hirebridge", "taleo",
)
# Aggregators / job boards: real jobs, but NOT verified-from-company. Checked first so e.g.
# an Indeed repost of a Lever job (source=indeed.com) isn't mislabelled verified.
_AGGREGATOR_TOKENS = (
    "indeed", "naukri", "linkedin", "glassdoor", "google", "unstop", "internshala",
    "cutshort", "wellfound", "monster", "shine", "foundit",
)

DELIVERABLE_TIERS = ("verified_ats", "likely_real")


def is_ats_source(source) -> bool:
    """True if the job came straight from a company ATS (not an aggregator repost)."""
    s = (source or "").lower()
    if any(a in s for a in _AGGREGATOR_TOKENS):
        return False
    return any(t in s for t in _ATS_TOKENS)


def quality_tier(source) -> str:
    """Source-trust label: verified_ats (direct company ATS) | likely_real (everything else)."""
    return "verified_ats" if is_ats_source(source) else "likely_real"
