import pytest
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone

from src.database.db import Database
from src.database.schemas import (
    RssFeedSchema,
    JobSchema,
)

# feed is jobs-only since the news split; the news db tests (channels, keywords,
# content_items, telegram_users, context_store) moved to ../pigeon-news-wip.

# ============================================================
# Fixtures
# ============================================================

@pytest.fixture
def mock_db():
    """
    Fully mocked Database instance.
    No real MongoDB connections.
    """
    with patch("src.database.db.MongoClient") as mock_client:
        instance = Database()

        # Mock collections (jobs-only)
        instance.jobs = MagicMock()
        instance.rss_feeds = MagicMock()
        instance.source_health = MagicMock()

        return instance


# ============================================================
# Initialization & Singleton
# ============================================================

def test_database_singleton():
    with patch("src.database.db.MongoClient"):
        db1 = Database()
        db2 = Database()

        assert db1 is db2


# ============================================================
# Utility Methods
# ============================================================

def test_dump_model_pydantic(mock_db):
    feed = RssFeedSchema(_id="f1", search_query="AI jobs", platform="rss")
    dumped = mock_db._dump_model(feed)

    assert dumped["_id"] == "f1"
    assert dumped["platform"] == "rss"


def test_dump_model_dict(mock_db):
    data = {"_id": "x"}
    assert mock_db._dump_model(data) == data


# ============================================================
# Jobs
# ============================================================

def test_add_jobs(mock_db):
    job = JobSchema(
        _id="job1",
        title="Engineer",
        job_url="url",
        source_url="src",
        source="lever",
        published_time=datetime.now(timezone.utc),
    )

    mock_db.jobs.bulk_write.return_value.upserted_count = 1

    inserted = mock_db.add_jobs([job])

    assert inserted == 1


def test_lock_specific_job_success(mock_db):
    mock_db.jobs.find_one_and_update.return_value = {
        "_id": "job1",
        "title": "Engineer",
        "job_url": "url",
        "source_url": "src",
        "source": "lever",
        "published_time": datetime.now(timezone.utc),
    }

    job = mock_db.lock_specific_job("job1")

    assert isinstance(job, JobSchema)


def test_lock_specific_job_not_found(mock_db):
    mock_db.jobs.find_one_and_update.return_value = None

    result = mock_db.lock_specific_job("job1")

    assert result is None


def test_update_job_status(mock_db):
    mock_db.jobs.update_one.return_value.matched_count = 1

    mock_db.update_job_status("job1", "failed", "boom")

    mock_db.jobs.update_one.assert_called_once()
