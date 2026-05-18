"""
Tests for closed-application detection.

Unit tests: Filter.is_application_closed()  ← logic lives here now
Integration tests: JobWorkerService.process_one_job() calls filter correctly
"""

import sys
from unittest.mock import MagicMock

# Block heavy ML imports before anything loads them.
sys.modules.setdefault("sentence_transformers", MagicMock())
sys.modules.setdefault("qdrant_client", MagicMock())
sys.modules.setdefault("qdrant_client.http", MagicMock())
sys.modules.setdefault("qdrant_client.http.models", MagicMock())
sys.modules.setdefault("qdrant_client.http.exceptions", MagicMock())

import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from src.extractors.jina_filter import Filter
from src.database.schemas import JobSchema


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

CLOSED_EXPLICIT = "No longer accepting applications\nThis role was posted 3 months ago."

# Real Jina response the user observed for a closed LinkedIn job —
# no description, login walls, "Get notified when a new job is posted" instead of Apply.
CLOSED_REAL_LINKEDIN = """
Title: United engineers hiring Fresher Engineering graduates | LinkedIn

Expand search

Fresher Engineering graduates
Mumbai, Maharashtra, India
14 hours ago  26 applicants

Sign in to access AI-powered advices

Seniority level - Entry level
Employment type - Full-time

Get notified when a new job is posted.

Set alert

## Similar jobs
"""

OPEN_CONTENT = """
Title: Senior Software Engineer at Acme Corp

We are hiring! Apply now.

Requirements:
- 5+ years Python experience
- Strong system design skills
"""


def _make_linkedin_job(job_id: str) -> JobSchema:
    return JobSchema(
        _id=job_id,
        title="Senior Software Engineer",
        company="Acme Corp",
        job_url="https://www.linkedin.com/jobs/view/123456789",
        source_url="https://www.linkedin.com/jobs/view/123456789",
        source="linkedin",
        published_time=datetime.now(timezone.utc),
        status="processing",
    )


# ---------------------------------------------------------------------------
# Unit tests — Filter.is_application_closed()
# ---------------------------------------------------------------------------

class TestIsApplicationClosed:
    def setup_method(self):
        self.f = Filter()

    def test_explicit_closed_phrase(self):
        is_closed, phrase = self.f.is_application_closed(CLOSED_EXPLICIT, "linkedin")
        assert is_closed is True
        assert phrase == "no longer accepting applications"

    def test_real_linkedin_closed_job(self):
        is_closed, phrase = self.f.is_application_closed(CLOSED_REAL_LINKEDIN, "linkedin")
        assert is_closed is True
        assert phrase == "get notified when a new job is posted"

    def test_open_job_not_flagged(self):
        is_closed, phrase = self.f.is_application_closed(OPEN_CONTENT, "linkedin")
        assert is_closed is False
        assert phrase is None

    def test_unknown_platform_never_flags(self):
        # Closed-looking text on an unknown platform must not false-positive.
        is_closed, phrase = self.f.is_application_closed(CLOSED_EXPLICIT, "naukri")
        assert is_closed is False
        assert phrase is None

    def test_case_insensitive(self):
        text = "NO LONGER ACCEPTING APPLICATIONS"
        is_closed, phrase = self.f.is_application_closed(text, "linkedin")
        assert is_closed is True

    # --- Indeed ---

    def test_indeed_expired_job(self):
        text = "This job has expired on Indeed\nReasons could include: the employer is not accepting applications."
        is_closed, phrase = self.f.is_application_closed(text, "indeed")
        assert is_closed is True
        assert phrase == "this job has expired"

    def test_indeed_no_longer_available(self):
        text = "This job is no longer available"
        is_closed, phrase = self.f.is_application_closed(text, "indeed")
        assert is_closed is True
        assert phrase == "this job is no longer available"

    def test_indeed_employer_not_accepting(self):
        text = "The employer is not accepting applications at this time."
        is_closed, phrase = self.f.is_application_closed(text, "indeed")
        assert is_closed is True
        assert phrase == "employer is not accepting applications"

    def test_indeed_open_job_not_flagged(self):
        text = "Software Engineer at Acme\nApply now\n5+ years Python required"
        is_closed, phrase = self.f.is_application_closed(text, "indeed")
        assert is_closed is False
        assert phrase is None


# ---------------------------------------------------------------------------
# Integration tests — worker calls filter, acts on the result
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_worker_marks_closed_and_stops_pipeline():
    """
    When is_application_closed returns True the worker must mark the job
    'closed' and not proceed to filter/AI/alert.
    """
    job = _make_linkedin_job("job-closed-001")

    with patch("src.services.job_worker.Database") as MockDb, \
         patch("src.services.job_worker.VectorStore"), \
         patch("src.services.job_worker.Fetcher") as MockFetcher, \
         patch("src.services.job_worker.Filter") as MockFilter, \
         patch("src.services.job_worker.Extractor") as MockExtractor, \
         patch("src.services.job_worker.GLOBAL_JINA_LIMITER") as MockLimiter, \
         patch("aiohttp.ClientSession"):

        MockLimiter.wait_for_slot = AsyncMock()
        db = MockDb.return_value
        fetcher = MockFetcher.return_value
        mock_filter = MockFilter.return_value
        extractor = MockExtractor.return_value

        fetcher.get_jina_content = AsyncMock(return_value=CLOSED_REAL_LINKEDIN)
        mock_filter.is_application_closed.return_value = (True, "get notified when a new job is posted")

        from src.services.job_worker import JobWorkerService
        service = JobWorkerService()

        await service.process_one_job(job, job_id="job-closed-001")

        db.update_job_status.assert_called_once_with("job-closed-001", "closed")
        mock_filter.filter_text.assert_not_called()
        extractor.extract_details_with_ai.assert_not_called()
        db.update_job_details.assert_not_called()


@pytest.mark.asyncio
async def test_worker_continues_pipeline_for_open_job():
    """
    When is_application_closed returns False the worker must proceed
    through filter → AI extraction → DB update.
    """
    job = _make_linkedin_job("job-open-001")

    with patch("src.services.job_worker.Database") as MockDb, \
         patch("src.services.job_worker.VectorStore"), \
         patch("src.services.job_worker.Fetcher") as MockFetcher, \
         patch("src.services.job_worker.Filter") as MockFilter, \
         patch("src.services.job_worker.Extractor") as MockExtractor, \
         patch("src.services.job_worker.GLOBAL_JINA_LIMITER") as MockLimiter, \
         patch("aiohttp.ClientSession"):

        MockLimiter.wait_for_slot = AsyncMock()
        db = MockDb.return_value
        fetcher = MockFetcher.return_value
        mock_filter = MockFilter.return_value
        extractor = MockExtractor.return_value

        fetcher.get_jina_content = AsyncMock(return_value=OPEN_CONTENT)
        mock_filter.is_application_closed.return_value = (False, None)
        mock_filter.filter_text.return_value = "cleaned job description text"
        extractor.extract_details_with_ai = AsyncMock(return_value={
            "company_name": "Acme Corp",
            "location": "Remote",
            "job_type": "Full-time",
            "experience_required": "5+ years",
            "salary_range": None,
            "job_summary": "Senior SWE role.",
            "tech_stack_must_have": ["Python"],
            "tech_stack_good_to_have": ["Go"],
        })

        from src.services.job_worker import JobWorkerService
        service = JobWorkerService()
        service.send_job_alert_to_bot = AsyncMock()

        await service.process_one_job(job, job_id="job-open-001")

        closed_calls = [c for c in db.update_job_status.call_args_list
                        if c.args == ("job-open-001", "closed")]
        assert not closed_calls, "Open job was incorrectly marked as closed"

        mock_filter.filter_text.assert_called_once()
        extractor.extract_details_with_ai.assert_called_once()
        db.update_job_details.assert_called_once()
