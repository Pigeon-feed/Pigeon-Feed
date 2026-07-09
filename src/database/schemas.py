from pydantic import BaseModel, Field, ConfigDict
from typing import Optional, Dict, Any, List
from datetime import datetime, timezone


class ChannelSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id")
    platform: str
    is_active: bool = True
    priority: int = Field(
        default=5, description="Base priority for all content from this channel (1-10)"
    )
    category: Optional[str] = None
    max_posts_to_fetch: Optional[int] = Field(
        default=50, description="Max posts to fetch during the initial bootstrap."
    )
    posts_to_fetch: int = Field(default=20)
    fetch_frequency_hours: int = Field(default=6)
    is_bootstrapped: bool = Field(default=False)
    follower_count: Optional[int] = None
    media_count: Optional[int] = None
    biography: Optional[str] = None
    last_checked_at: Optional[datetime] = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    last_fetched_id: Optional[str] = None  # Renamed for generic use


# --- Content Item and Metadata Schemas ---
class ProcessingMetadata(BaseModel):
    worker_id: Optional[str] = None
    processing_time_sec: Optional[float] = None
    model_used: Optional[str] = "gemini-2.0-flash"


class ContentItemSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id")  # Tweet ID or Instagram shortcode
    source_url: str
    platform: str
    channel_username: str
    status: str = Field(
        default="pending", description="pending|processing|completed|failed"
    )
    priority: int = Field(default=1)

    # --- Core Content & Metadata ---
    upload_date: datetime
    text_content: Optional[str] = None
    hashtags: Optional[List[str]] = None
    post_type: Optional[str] = None  # 'tweet', 'quote', 'reel', 'post'

    # --- Media (Crucial for Downloader) ---
    media_urls: List[str] = Field(
        default_factory=list, description="List of direct URLs to images or videos"
    )

    # --- Engagement Metrics (For Priority Analysis) ---
    likes: Optional[int] = None
    # retweet_count: Optional[int] = None
    # reply_count: Optional[int] = None
    # quote_count: Optional[int] = None
    view_count: Optional[int] = None

    discovery_source: Optional[str] = Field(
        None, description="e.g., 'channel:OpenAI' or 'keyword:AI research'"
    )

    # --- Processing Fields ---
    added_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    processed_at: Optional[datetime] = None

    final_summary_report: Optional[str] = None
    structured_summary: Optional[Dict[str, Any]] = None

    is_digested: bool = Field(
        default=False, description="True if this item has been included in a digest"
    )
    error_message: Optional[str] = None


class TelegramUserSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    chat_id: int = Field(..., alias="_id")
    username: Optional[str] = None
    first_name: Optional[str] = None
    is_active: bool = Field(
        default=True, description="False if the user has blocked the bot"
    )
    subscribed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class KeywordSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id", description="The search keyword or phrase itself")
    is_active: bool = True
    priority: int = Field(
        default=1, description="Priority for fetching this keyword (1-10)"
    )
    posts_to_fetch: int = Field(
        default=50, description="Number of recent tweets to fetch."
    )
    fetch_frequency_hours: int = Field(default=4, description="How often to re-fetch.")
    last_checked_at: Optional[datetime] = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )


class DigestSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id", description="e.g., 'digest-2025-11-06-am'")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sent_at: Optional[datetime] = None
    status: str = Field(
        default="pending", description="pending | generated | sent | failed"
    )

    # This is the list of item IDs (from ContentItemSchema) included in this digest
    content_item_ids: List[str] = Field(default_factory=list)

    # This is the final, big Markdown string you send to Telegram
    final_digest_markdown: Optional[str] = None
    error_message: Optional[str] = None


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
    company: Optional[str] = Field(None, description="Clean company name (AI-enhanced)")
    location: Optional[str] = Field(None, description="Job location (AI-enhanced)")
    job_type: Optional[str] = Field(
        None, description="e.g., Full-time, Contract (AI-enhanced)"
    )

    job_url: str = Field(..., description="The direct, clean URL to the job posting")
    source_url: str = Field(
        ..., description="The original URL from the RSS feed (for debugging)"
    )
    source: str = Field(..., description="The domain of the job, e.g., 'naukri.com'")
    category: Optional[str] = Field(
        None,
        description="Category detected from the source RSS feed, e.g., 'Development'",
    )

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
        None, description="Fuzzy key (company + normalized title) for cross-posting dedup"
    )
    ghost_tier: Optional[str] = Field(
        None, description="Ghost-filter verdict: likely_real | caution | likely_ghost"
    )


class ContextStoreSchema(BaseModel):
    """
    Stores persistent conversational or contextual memory for long-lived AI agents
    like the digest bot, summarizer, or planner.
    """

    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(
        ..., alias="_id", description="Unique identifier, e.g. 'digestbot_chat'"
    )
    history: Optional[List[Dict[str, Any]]] = Field(
        default_factory=list,
        description="Structured list of chat messages or state data to resume context.",
    )
    last_updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default_factory=dict,
        description="Optional metadata, e.g., model name, token usage, version info.",
    )
