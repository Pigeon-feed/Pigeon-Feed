import pytest
from datetime import datetime, timezone
from pydantic import ValidationError

from src.database.schemas import (
    ChannelSchema,
    ProcessingMetadata,
    ContentItemSchema,
    TelegramUserSchema,
    KeywordSchema,
    DigestSchema,
    RssFeedSchema,
    JobSchema,
    ContextStoreSchema,
)

# ============================================================
# ChannelSchema
# ============================================================

def test_channel_schema_valid():
    channel = ChannelSchema(
        _id="channel_1",
        platform="twitter",
    )

    assert channel.id == "channel_1"
    assert channel.platform == "twitter"
    assert channel.is_active is True
    assert channel.priority == 5
    assert channel.posts_to_fetch == 20
    assert isinstance(channel.last_checked_at, datetime)


def test_channel_schema_missing_required_fields():
    with pytest.raises(ValidationError):
        ChannelSchema(platform="twitter")


# ============================================================
# ProcessingMetadata
# ============================================================

def test_processing_metadata_defaults():
    meta = ProcessingMetadata()

    assert meta.worker_id is None
    assert meta.processing_time_sec is None
    assert meta.model_used == "gemini-2.0-flash"


def test_processing_metadata_custom_values():
    meta = ProcessingMetadata(
        worker_id="worker-1",
        processing_time_sec=1.23,
        model_used="gpt-4",
    )

    assert meta.worker_id == "worker-1"
    assert meta.processing_time_sec == 1.23
    assert meta.model_used == "gpt-4"


# ============================================================
# ContentItemSchema
# ============================================================

def test_content_item_schema_valid():
    item = ContentItemSchema(
        _id="tweet_123",
        source_url="https://x.com/post",
        platform="twitter",
        channel_username="openai",
        upload_date=datetime.now(timezone.utc),
    )

    assert item.id == "tweet_123"
    assert item.status == "pending"
    assert item.priority == 1
    assert item.media_urls == []
    assert item.is_digested is False
    assert isinstance(item.added_at, datetime)


def test_content_item_schema_missing_required_fields():
    with pytest.raises(ValidationError):
        ContentItemSchema(
            _id="bad_item",
            platform="twitter",
        )


# ============================================================
# TelegramUserSchema
# ============================================================

def test_telegram_user_schema_valid():
    user = TelegramUserSchema(_id=123456)

    assert user.chat_id == 123456
    assert user.is_active is True
    assert isinstance(user.subscribed_at, datetime)


def test_telegram_user_schema_missing_id():
    with pytest.raises(ValidationError):
        TelegramUserSchema()


# ============================================================
# KeywordSchema
# ============================================================

def test_keyword_schema_valid():
    keyword = KeywordSchema(_id="AI jobs")

    assert keyword.id == "AI jobs"
    assert keyword.is_active is True
    assert keyword.priority == 1
    assert keyword.posts_to_fetch == 50
    assert isinstance(keyword.last_checked_at, datetime)


def test_keyword_schema_missing_id():
    with pytest.raises(ValidationError):
        KeywordSchema()


# ============================================================
# DigestSchema
# ============================================================

def test_digest_schema_valid():
    digest = DigestSchema(_id="digest-2025-01-01-am")

    assert digest.id == "digest-2025-01-01-am"
    assert digest.status == "pending"
    assert digest.content_item_ids == []
    assert isinstance(digest.created_at, datetime)


def test_digest_schema_missing_id():
    with pytest.raises(ValidationError):
        DigestSchema()


# ============================================================
# RssFeedSchema
# ============================================================

def test_rss_feed_schema_valid():
    feed = RssFeedSchema(
        _id="https://example.com/rss",
        search_query="AI jobs",
        platform="rss",
    )

    assert feed.id == "https://example.com/rss"
    assert feed.is_active is True
    assert isinstance(feed.updated_at, datetime)


def test_rss_feed_schema_missing_required_fields():
    with pytest.raises(ValidationError):
        RssFeedSchema(_id="rss_only")


# ============================================================
# JobSchema
# ============================================================

def test_job_schema_valid_data():
    job = JobSchema(
        _id="hash_123",
        title="DevOps Engineer",
        job_url="https://example.com/job",
        source_url="https://rss.com/feed",
        source="lever",
        published_time=datetime.now(timezone.utc),
    )

    assert job.id == "hash_123"
    assert job.status == "pending"
    assert job.tech_stack_must_have == []
    assert job.tech_stack_good_to_have == []


def test_job_schema_missing_required_fields():
    with pytest.raises(ValidationError):
        JobSchema(title="Engineer")


def test_job_schema_invalid_status_allowed_for_now():
    job = JobSchema(
        _id="hash_456",
        title="Cloud Architect",
        job_url="https://example.com/job",
        source_url="https://rss.com/feed",
        source="greenhouse",
        published_time=datetime.now(timezone.utc),
        status="wrong_status",
    )

    assert job.status == "wrong_status"


# ============================================================
# ContextStoreSchema
# ============================================================

def test_context_store_schema_valid():
    ctx = ContextStoreSchema(_id="digestbot_chat")

    assert ctx.id == "digestbot_chat"
    assert ctx.history == []
    assert ctx.metadata == {}
    assert isinstance(ctx.last_updated_at, datetime)


def test_context_store_schema_missing_id():
    with pytest.raises(ValidationError):
        ContextStoreSchema()
