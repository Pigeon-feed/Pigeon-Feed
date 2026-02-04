import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
from src.database.schemas import JobSchema, RssFeedSchema
from src.services.job_discoverer import JobDiscovererService

# --- FIXTURES ---

@pytest.fixture
def mock_rss_feed():
    """Returns a valid RssFeedSchema instance."""
    return RssFeedSchema(
        _id="https://example.com/rss/python",
        search_query="python developer",
        platform="upwork",
        is_active=True
    )

@pytest.fixture
def mock_job_data():
    """Returns a valid JobSchema instance with all required fields."""
    return JobSchema(
        _id="job_hash_12345",
        title="Senior Python Engineer",
        company="Tech Innovations Inc",
        job_url="https://upwork.com/jobs/123",
        source_url="https://example.com/rss/python",
        source="upwork.com",
        published_time=datetime.now(timezone.utc),
        status="pending"
    )

# --- TESTS ---

@pytest.mark.asyncio
async def test_run_once_success_flow(mock_rss_feed, mock_job_data):
    """
    Verifies that run_once correctly processes a feed and saves the job.
    """
    with patch("src.services.job_discoverer.Database") as MockDb, \
         patch("src.services.job_discoverer.JobFeedParser") as MockParser:
        
        db_instance = MockDb.return_value
        db_instance.get_all_active_rss_feeds.return_value = [mock_rss_feed]
        db_instance.add_jobs.return_value = 1
        
        parser_instance = MockParser.return_value
        # The parser returns a list of JobSchema objects
        parser_instance.parse_feed = AsyncMock(return_value=[mock_job_data])
        
        service = JobDiscovererService()
        await service.run_once(batch_run_id="test-run-001")
        
        # Assertions
        db_instance.get_all_active_rss_feeds.assert_called_once()
        db_instance.mark_rss_feed_checked.assert_called_with(mock_rss_feed.id)
        db_instance.add_jobs.assert_called_once_with([mock_job_data])

@pytest.mark.asyncio
async def test_run_once_handles_parser_failure(mock_rss_feed):
    """
    Ensures that even if the parser crashes, the feed is marked as checked.
    """
    with patch("src.services.job_discoverer.Database") as MockDb, \
         patch("src.services.job_discoverer.JobFeedParser") as MockParser:
        
        db_instance = MockDb.return_value
        db_instance.get_all_active_rss_feeds.return_value = [mock_rss_feed]
        
        parser_instance = MockParser.return_value
        parser_instance.parse_feed.side_effect = Exception("Failed to connect to RSS source")
        
        service = JobDiscovererService()
        await service.run_once(batch_run_id="test-fail-run")
        
        # Verification: mark_rss_feed_checked MUST be called in the 'finally' block
        db_instance.mark_rss_feed_checked.assert_called_with(mock_rss_feed.id)
        db_instance.add_jobs.assert_not_called()