import pytest
from datetime import datetime, timezone
from pydantic import ValidationError

from src.database.schemas import (
    RssFeedSchema,
    JobSchema,
)

# feed is jobs-only since the news split; the news-schema tests moved to
# ../pigeon-news-wip. Only the RSS + Job schemas remain here.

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


def test_job_schema_defaults_expireat_2d_and_undelivered():
    from datetime import timedelta
    job = JobSchema(_id="x", title="SE", job_url="u", source_url="s", source="lever")
    assert job.delivered is False
    assert job.expireAt is not None
    delta = job.expireAt - datetime.now(timezone.utc)
    assert timedelta(days=1) < delta <= timedelta(days=2)       # retention cut 10 -> 7 -> 2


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
