import pytest
from types import SimpleNamespace
from datetime import datetime

from src.discovery.feed_parser import JobFeedParser
from src.database.schemas import RssFeedSchema, JobSchema


# ---------------------------------------------------------
# FIXTURES
# ---------------------------------------------------------

@pytest.fixture
def parser(mocker):
    parser = JobFeedParser(session=mocker.Mock())

    parser.validate_and_clean_url = mocker.Mock(
        return_value="https://jobs.lever.co/google/abcd1234"
    )
    parser._detect_platform_config = mocker.Mock(
        return_value=SimpleNamespace(name="lever")
    )
    parser._parse_published_time = mocker.Mock(
        return_value=datetime(2024, 1, 1)
    )

    return parser


@pytest.fixture
def feed():
    return RssFeedSchema(
        id="feed1",
        url="https://example.com/rss",
        platform="lever",
        category="engineering",
        search_query="software engineer",
        active=True,
        last_checked_at=None,
    )


@pytest.fixture
def entry():
    return {
        "link": "https://google.com/url?url=https://jobs.lever.co/google/abcd1234",
        "title": "Senior Software Engineer – Apply Now",
        "published": "Mon, 01 Jan 2024 10:00:00 GMT",
    }


# ---------------------------------------------------------
# TESTS
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_process_single_entry_returns_none_if_no_link(parser, feed):
    entry = {"title": "No link job"}

    result = await parser._process_single_entry(entry, feed)

    assert result is None


@pytest.mark.asyncio
async def test_process_single_entry_extracts_real_url_from_google_redirect(parser, feed, entry):
    result = await parser._process_single_entry(entry, feed)

    assert result is not None
    assert result.job_url == "https://jobs.lever.co/google/abcd1234"
    assert result.source_url == entry["link"]


@pytest.mark.asyncio
async def test_process_single_entry_rejects_invalid_job_url(parser, feed, entry):
    parser.validate_and_clean_url.return_value = None

    result = await parser._process_single_entry(entry, feed)

    assert result is None


@pytest.mark.asyncio
async def test_process_single_entry_sets_platform_from_feed_override(parser, entry):
    feed = RssFeedSchema(
        id="feed2",
        url="https://example.com/rss",
        platform="linkedin",
        category="engineering",
        search_query="software engineer",
        active=True,
        last_checked_at=None,
    )

    result = await parser._process_single_entry(entry, feed)

    assert result.source == "linkedin"


@pytest.mark.asyncio
async def test_process_single_entry_creates_valid_jobschema(parser, feed, entry):
    result = await parser._process_single_entry(entry, feed)

    assert isinstance(result, JobSchema)
    assert result.status == "pending"
    assert result.source == "lever"
    assert result.category == "engineering"
    assert result.published_time.year == 2024


@pytest.mark.asyncio
async def test_process_single_entry_handles_internal_exception(parser, feed, entry):
    parser._detect_platform_config.side_effect = Exception("Boom")

    result = await parser._process_single_entry(entry, feed)

    assert result is None
