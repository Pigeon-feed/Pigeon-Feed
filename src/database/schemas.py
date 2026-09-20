from pydantic import BaseModel, Field, ConfigDict
from typing import Optional, List
from datetime import datetime, timezone, timedelta

# Default retention: jobs expire 10 days after they're created (Mongo TTL index on expireAt).
# Cut from 14 (framework §9.4); repost/age-laundering memory lives longer in the seen_jobs ledger.
_RETENTION_DAYS = 10


# feed is jobs-only since the news split. The former news schemas (ChannelSchema,
# ContentItemSchema, KeywordSchema, DigestSchema, ProcessingMetadata,
# ContextStoreSchema, TelegramUserSchema) live in ../pigeon-news-wip.


class RssFeedSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id", description="The RSS feed URL")
    email_owner: Optional[str] = Field(None, description="Email of the person who added this feed")

    search_query: str
    platform: str
    category: Optional[str] = None
    is_active: bool = True
    updated_at: Optional[datetime] = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )


class JobSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(
        ..., alias="_id", description="A unique ID, e.g., hash of the job_url"
    )
    title: str = Field(..., description="Clean job title")
    raw_title: Optional[str] = None
    company: Optional[str] = Field(None, description="Clean company name (AI-enhanced)")
    location: Optional[str] = Field(None, description="Job location (AI-enhanced)")
    raw_location: Optional[str] = None
    location_source: Optional[str] = None
    job_type: Optional[str] = Field(
        None, description="e.g., Full-time, Contract (AI-enhanced)"
    )
    job_types: List[str] = Field(
        default_factory=list,
        description="Canonical employment-type set for gating, e.g. "
                    "['full_time', 'internship']; see normalize.canonical_job_types",
    )
    job_type_raw: Optional[str] = Field(
        None, description="Unmodified source value, stringified only for storage")
    job_type_source: Optional[str] = Field(None, description="source | title | None")
    job_type_confidence: str = Field(
        default="unknown", description="reported | inferred | unknown")

    job_url: str = Field(..., description="The direct, clean URL to the job posting")
    source_url: str = Field(
        ..., description="The original URL from the RSS feed (for debugging)"
    )
    source: str = Field(..., description="The domain of the job, e.g., 'naukri.com'")

    published_time: Optional[datetime] = Field(
        None, description="Real posted date (None if the source doesn't expose one)"
    )
    added_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    job_summary: Optional[str] = Field(
        None, description="A 1-2 sentence summary from the AI worker"
    )
    experience_required: Optional[str] = Field(
        None, description="e.g., '2+ years', 'Entry-level' (from AI)"
    )
    experience_source: Optional[str] = Field(
        None,
        description=("Where experience_required came from: jd | structured | board_label | "
                     "title | None. 'title' means it was INFERRED from a seniority word and "
                     "no description was read -- measured 2026-08-27, that inference agreed "
                     "with the real JD 0 times out of 72. Written so the value can be traced, "
                     "and so a later reader (or the bot) can weigh it differently."),
    )
    salary_range: Optional[str] = Field(
        None, description="e.g., '$120k - $140k', 'Up to ₹20 LPA' (from AI)"
    )
    tech_stack_must_have: List[str] = Field(
        default_factory=list, description="List of required technologies (from AI)"
    )
    tech_stack_good_to_have: List[str] = Field(
        default_factory=list, description="List of preferred technologies (from AI)"
    )

    status: str = Field(
        default="pending", description="pending | processing | processed | failed"
    )
    processing_started_at: Optional[datetime] = Field(
        None, description="When the worker picked up this job"
    )
    updated_at: Optional[datetime] = Field(
        None, description="When the job was last updated by the worker"
    )
    error_message: Optional[str] = Field(
        None, description="Error message if status is 'failed'"
    )

    # --- Ingester hygiene (ATS / JobSpy tiers) ---
    dedup_key: Optional[str] = Field(
        None, description="Fuzzy key (company + normalized title + location) for cross-post dedup"
    )

    # --- Quality (source-trust label; reposts live in the seen_jobs ledger now) ---
    first_seen: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Earliest time we ingested this role",
    )
    repost_count: int = Field(
        default=0, description="Legacy field (repost memory now lives in the seen_jobs ledger)"
    )
    quality_tier: Optional[str] = Field(
        None, description="Source-trust label: verified_ats | likely_real"
    )
    staffing_shell: bool = Field(
        False,
        description="Company matches the recruiter/staffing-shell blocklist "
                    "(categorize._is_blocked). Marked, never silently cleaned: the job "
                    "still ingests and delivers; modes read the mark later.",
    )
    retrieval_target_id: Optional[str] = None
    retrieval_query: Optional[str] = None
    retrieval_query_kind: Optional[str] = None
    retrieval_vocabulary_version: Optional[str] = None
    retrieval_role_id: Optional[str] = None
    detail_status: Optional[str] = Field(
        None,
        description=("pending | done | unavailable. Set when a source could not fetch the job "
                     "description it needed to place the experience, so a later sweep can. "
                     "None means nothing was owed."),
    )
    role_evidence_text: Optional[str] = Field(
        None, description="At most 1,600 role-neutral source characters describing duties"
    )
    role_evidence_status: str = Field(
        default="unavailable", description="pending | available | unavailable"
    )
    role_evidence_route: Optional[str] = None
    role_evidence_hash: Optional[str] = None
    role_evidence_version: Optional[str] = None

    # --- Phase 1 delivery / retention ---
    delivered: bool = Field(
        default=False, description="True once the delivery worker has pushed this to the bot"
    )
    expireAt: Optional[datetime] = Field(
        default_factory=lambda: datetime.now(timezone.utc) + timedelta(days=_RETENTION_DAYS),
        description="Mongo TTL expiry (created + retention window); drives the TTL index",
    )
