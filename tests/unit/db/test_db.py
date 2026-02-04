import pytest
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone

from src.database.db import Database
from src.database.schemas import (
    ChannelSchema,
    TelegramUserSchema,
    KeywordSchema,
    ContentItemSchema,
    JobSchema,
)
from tests.fixtures.conftest import mock_db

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

        # Mock collections
        instance.channels = MagicMock()
        instance.content_items = MagicMock()
        instance.telegram_users = MagicMock()
        instance.keywords = MagicMock()
        instance.jobs = MagicMock()
        instance.rss_feeds = MagicMock()
        instance.context_store = MagicMock()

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
    channel = ChannelSchema(_id="ch1", platform="twitter")
    dumped = mock_db._dump_model(channel)

    assert dumped["_id"] == "ch1"
    assert dumped["platform"] == "twitter"


def test_dump_model_dict(mock_db):
    data = {"_id": "x"}
    assert mock_db._dump_model(data) == data


# ============================================================
# Telegram Users
# ============================================================

def test_add_telegram_user(mock_db):
    user = TelegramUserSchema(_id=123)

    mock_db.add_telegram_user(user)

    mock_db.telegram_users.update_one.assert_called_once()


def test_set_telegram_user_active_status(mock_db):
    mock_db.set_telegram_user_active_status(123, False)

    mock_db.telegram_users.update_one.assert_called_once_with(
        {"_id": 123},
        {"$set": {"is_active": False}},
    )


def test_get_all_active_chat_ids(mock_db):
    mock_db.telegram_users.find.return_value = [
        {"_id": 1},
        {"_id": 2},
    ]

    result = mock_db.get_all_active_chat_ids()

    assert result == {1, 2}


# ============================================================
# Channels
# ============================================================

def test_add_channel(mock_db):
    channel = ChannelSchema(_id="ch1", platform="twitter")

    mock_db.add_channel(channel)

    mock_db.channels.update_one.assert_called_once()


def test_add_channel_missing_id_raises(mock_db):
    channel = ChannelSchema(_id="ch1", platform="twitter")
    channel_dict = channel.model_dump(by_alias=True)
    channel_dict["_id"] = None

    with patch.object(mock_db, "_dump_model", return_value=channel_dict):
        with pytest.raises(ValueError):
            mock_db.add_channel(channel)


def test_get_due_channels(mock_db):
    mock_db.channels.find.return_value.sort.return_value = [
        {"_id": "ch1", "platform": "instagram"},
        {"_id": "ch2", "platform": "instagram"},
    ]

    result = mock_db.get_due_channels()

    assert len(result) == 2
    assert all(isinstance(c, ChannelSchema) for c in result)


# ============================================================
# Keywords
# ============================================================

def test_add_keyword(mock_db):
    keyword = KeywordSchema(_id="AI")

    mock_db.add_keyword(keyword)

    mock_db.keywords.update_one.assert_called_once()


def test_get_due_keywords(mock_db):
    mock_db.keywords.find.return_value.sort.return_value = [
        {"_id": "AI"},
        {"_id": "ML"},
    ]

    result = mock_db.get_due_keywords()

    assert len(result) == 2
    assert all(isinstance(k, KeywordSchema) for k in result)


# ============================================================
# Content Items
# ============================================================

def test_filter_existing_ids(mock_db):
    mock_db.db.content_items.find.return_value = [
        {"_id": "a"},
        {"_id": "b"},
    ]

    existing = mock_db.filter_existing_ids(["a", "b", "c"])

    assert existing == {"a", "b"}


def test_filter_existing_ids_empty_input(mock_db):
    assert mock_db.filter_existing_ids([]) == set()


def test_add_content_items(mock_db):
    items = [
        ContentItemSchema(
            _id="1",
            source_url="url",
            platform="twitter",
            channel_username="user",
            upload_date=datetime.now(timezone.utc),
        )
    ]

    mock_db.content_items.bulk_write.return_value.upserted_count = 1

    inserted = mock_db.add_content_items(items)

    assert inserted == 1
    mock_db.content_items.bulk_write.assert_called_once()


def test_claim_pending_item(mock_db):
    mock_db.content_items.find_one_and_update.return_value = {"_id": "x"}

    result = mock_db.claim_pending_item()

    assert result["_id"] == "x"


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


# ============================================================
# RSS & Context
# ============================================================

def test_get_digestbot_chat_history(mock_db):
    mock_db.context_store.find_one.return_value = {
        "_id": "digestbot_chat",
        "history": ["hi"],
    }

    history = mock_db.get_digestbot_chat_history()

    assert history == ["hi"]


def test_save_digestbot_chat_history(mock_db):
    mock_db.save_digestbot_chat_history(["hello"])

    mock_db.context_store.update_one.assert_called_once()
