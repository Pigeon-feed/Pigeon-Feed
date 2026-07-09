"""Shared test fixtures + factories for the feed (jobs) test suite.

Auto-discovered by pytest (tests/conftest.py). Provides:
  - `_reset_db_singleton` (autouse): isolates the process-wide Database singleton per test
  - `mock_db`: an in-memory Database backed by mongomock (real query behaviour, no Mongo)
  - `make_job(**overrides)`: factory for a valid JobSchema
"""
import pytest
import mongomock
from datetime import datetime, timezone

from src.database.db import Database
from src.database.schemas import JobSchema


@pytest.fixture(autouse=True)
def _reset_db_singleton():
    """Database is a process-wide singleton; reset it around every test for isolation."""
    Database._instance = None
    yield
    Database._instance = None


@pytest.fixture
def mock_db(mocker):
    """In-memory Database backed by mongomock — real query behaviour, no external Mongo."""
    mocker.patch("src.database.db.MongoClient", mongomock.MongoClient)
    return Database()


def make_job(**overrides):
    """Factory for a valid JobSchema. Pass `_id` for the id; override any other field."""
    data = dict(
        _id="job-1",
        title="Software Engineer",
        job_url="https://example.com/job-1",
        source_url="https://rss.example.com/1",
        source="lever",
        category="software engineering and development",
        published_time=datetime.now(timezone.utc),
        status="pending",
    )
    data.update(overrides)
    return JobSchema(**data)
