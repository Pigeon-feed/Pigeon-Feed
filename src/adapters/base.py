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
from typing import List, Optional, Protocol, runtime_checkable

from src.registry import pacing


def failed_board_result(board, why):
    """The result row a board adapter returns when a fetch produced nothing, tagged with WHY.

    `why` is a source verdict (src/sources/jobspy.verdict_for_exception) or a pacing outcome;
    both land on an outcome. This exists because the ways a board fetch can fail -- unreachable,
    refused, no fetcher for the platform, an API that no longer parses -- used to arrive at the
    registry as one indistinguishable `ok: False`, and the queue then slept on all of them for
    the same length of time. See src/registry/pacing.py for what that cost.
    """
    return {"board": board, "raws": [], "india_count": 0, "total": 0,
            "ok": False, "outcome": pacing.outcome_for_verdict(why)}


@dataclass
class RawJob:
    """A job as a source produced it, before the pipeline classifies/ghost-filters/
    dedups/writes it."""
    title: str
    url: str
    company: str = ""
    location: str = "India"
    job_type: Optional[str] = None
    published: Optional[datetime] = None   # real posted date, or None if unknown
    # HOW MUCH of `published` the source actually stated: "exact" | "hour" | "day", or None when
    # there is no date at all. Set at the parse site, next to the format that produced it -- the
    # same shape as `experience` / `experience_source` below, and for the same reason.
    #
    # Without it every source's date is rendered to a user as a wall clock, and three of them do
    # not have one: measured over 7 days, 62% of Indeed cards read "Posted: 10:30 AM IST" (which
    # is midnight in New York) and 100% of Workable and Zoho Recruit cards read "5:30 AM IST"
    # (midnight UTC). None of those times were ever published by anybody.
    #
    # An adapter that leaves it None is treated as "day", never "exact" -- see
    # src/pipeline/precision.py. Assuming precision we do not have is the bug this ends.
    published_precision: Optional[str] = None
    experience: Optional[str] = None
    source: str = ""        # job domain, e.g. "greenhouse.io", "naukri.com"
    source_tag: str = ""    # provenance, e.g. "ats:greenhouse", "jobspy:indeed:India"
    extra: str = ""         # extra text (description/dept) to strengthen classification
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
    # True when this row NEEDED its job description to place the experience and could not
    # get it -- a slow or benched proxy, a refused detail request. Without this the row is
    # written with an unknown experience, the scorer reads unknown as MATCH-ALL, and it is
    # sent to freshers and seniors alike. Nothing ever revisits it, because the structured
    # sources set needs_enrichment=False. The flag is what lets a later sweep finish the job.
    detail_pending: bool = False


@runtime_checkable
class SourceAdapter(Protocol):
    """Structural type every source adapter satisfies."""
    name: str               # stable id, e.g. "jobspy", "naukri", "ats"
    needs_enrichment: bool  # False = structured (lands processed); True = RSS (pending)
    source_scoped: bool     # True when the source already scoped to tech -> trust it
    # True when `RawJob.extra` is free job-description PROSE rather than a structured field
    # (a work-function, a skills list). The classifier trusts the two very differently -- see
    # classify_category. Optional: adapters that do not set it are treated as structured.
    extra_is_prose: bool

    def fetch(self) -> List[RawJob]:
        ...
