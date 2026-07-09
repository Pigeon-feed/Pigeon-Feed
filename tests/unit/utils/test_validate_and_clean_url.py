import pytest
from src.discovery.feed_parser import JobFeedParser


@pytest.fixture
def parser():
    return JobFeedParser(session=None)


# ---------------------------------------------------------
# VALID job URLs (should be accepted)
# ---------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://jobs.lever.co/google/a1b2c3d4-e5f6",
    "https://company.workdayjobs.com/en-US/job/DevOps/12345/apply",
    "https://careers.icims.com/jobs/1234/devops-engineer/job",
    "https://unstop.com/jobs/software-engineer-12345/amp",
])
def test_validate_and_clean_url_accepts_valid_job_urls(parser, url):
    cleaned = parser.validate_and_clean_url(url)
    assert cleaned is not None
    assert isinstance(cleaned, str)


# ---------------------------------------------------------
# INVALID URLs for KNOWN platforms
# ---------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://jobs.lever.co/google",            # lever company page
    "https://careers.icims.com/search/jobs",   # icims search page
])
def test_validate_and_clean_url_rejects_non_job_urls(parser, url):
    cleaned = parser.validate_and_clean_url(url)
    assert cleaned is None


# ---------------------------------------------------------
# UNKNOWN platforms are allowed
# ---------------------------------------------------------

def test_validate_and_clean_url_allows_unknown_platform_urls(parser):
    url = "https://example.com/about-us"
    cleaned = parser.validate_and_clean_url(url)
    assert cleaned == "https://example.com/about-us"


# ---------------------------------------------------------
# CLEANING behavior
# ---------------------------------------------------------

def test_validate_and_clean_url_applies_platform_cleaner(parser):
    url = "https://jobs.lever.co/google/a1b2c3d4-e5f6?source=linkedin"
    cleaned = parser.validate_and_clean_url(url)
    assert cleaned == "https://jobs.lever.co/google/a1b2c3d4-e5f6"


def test_validate_and_clean_url_strips_query_for_unknown_platform(parser):
    url = "https://example.com/job/123?utm_source=google"
    cleaned = parser.validate_and_clean_url(url)
    assert cleaned == "https://example.com/job/123"
