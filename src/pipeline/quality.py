"""Quality gate (Phase 2 L1) — the single biggest delivery-quality lever.

Assigns each job a `quality_tier` so delivery can prefer real, applyable roles and
suppress noise. Cheapest-highest-impact signals we can compute from data we already
control (see .plan/specs/2026-07-10-phase2-filter-design.md):

  - source-trust  : ATS-API origin (greenhouse/lever/ashby/...) == "verified by
                    construction" (this is hiring.cafe's whole value prop).
  - ghost verdict : the existing ghost_tier (age/evergreen/staffing heuristics).
  - age-laundering / reposts : layered in by 2a.4 (first_seen vs claimed date).

Tiers (best -> worst): verified_ats > likely_real > low_signal > likely_ghost > rejected.
(`rejected` = hard_reject scams, dropped before this; `likely_ghost` dropped at ingest.)
Deliverable by default = verified_ats + likely_real; low_signal is a later opt-in.

Pure functions, no network.
"""

# Company-ATS vendors: a job sourced directly from one of these is applyable "by
# construction" (the posting IS the company's live req).
_ATS_TOKENS = (
    "greenhouse", "lever.co", "ashby", "workable", "smartrecruiters", "keka",
    "zohorecruit", "greythr", "breezy", "freshteam", "oracle", "icims", "avature",
    "workday", "myworkdayjobs",
)
# Aggregators / job boards: real jobs, but NOT verified-from-company — they must earn
# trust via the ghost verdict. Checked first so e.g. an Indeed repost of a Lever job
# (source=indeed.com) isn't mislabelled verified.
_AGGREGATOR_TOKENS = (
    "indeed", "naukri", "linkedin", "glassdoor", "google", "unstop", "internshala",
    "cutshort", "wellfound", "monster", "shine", "foundit",
)

DELIVERABLE_TIERS = ("verified_ats", "likely_real")
# A role reappearing this many times across ingest runs reads as evergreen/pipeline
# (age-laundering) -> demote to low_signal. Used at ingest + by db.record_reposts.
REPOST_DEMOTE_THRESHOLD = 3


def is_ats_source(source) -> bool:
    """True if the job came straight from a company ATS (not an aggregator repost)."""
    s = (source or "").lower()
    if any(a in s for a in _AGGREGATOR_TOKENS):
        return False
    return any(t in s for t in _ATS_TOKENS)


def quality_tier(source, ghost_verdict, *, repost_count: int = 0, laundered: bool = False):
    """Map (source-trust, ghost verdict, repost/laundering) -> (tier, reasons).

    `ghost_verdict` is the existing ghost_tier: likely_real | caution | likely_ghost.
    `repost_count` / `laundered` come from 2a.4 (default 0/False until then).
    """
    reasons = []

    if ghost_verdict == "likely_ghost":
        return "likely_ghost", ["ghost"]

    ats = is_ats_source(source)
    if ats:
        reasons.append("ats-origin")

    # Age-laundering or heavy reposting demotes even an otherwise-clean job.
    if laundered:
        reasons.append("age-laundered")
    if repost_count >= REPOST_DEMOTE_THRESHOLD:
        reasons.append("frequent-repost")
    demoted = laundered or repost_count >= REPOST_DEMOTE_THRESHOLD

    if ghost_verdict == "caution":
        reasons.append("ghost-caution")
        # ATS + caution is still trustworthy enough to deliver; non-ATS caution isn't.
        tier = "likely_real" if (ats and not demoted) else "low_signal"
        return tier, reasons

    # ghost_verdict == "likely_real" (or unknown)
    if ats and not demoted:
        return "verified_ats", reasons
    if demoted:
        return "low_signal", reasons
    return "likely_real", reasons
