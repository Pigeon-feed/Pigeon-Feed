"""Characterization tests for the source adapters (Stage C).

Each adapter's underlying fetcher is mocked with sample rows; we assert the
fetch()->[RawJob] mapping (fields, source tagging, date normalization). No network,
no browser, no DB.
"""
from datetime import datetime, timezone

import pytest

from src.adapters.base import RawJob, SourceAdapter
from src.adapters.wellfound import WellfoundAdapter
from src.adapters.naukri import NaukriAdapter
from src.adapters.niche import NicheAdapter
from src.adapters.jobspy import JobSpyAdapter
from src.adapters.ats import AtsAdapter
from src.adapters.workday import WorkdayAdapter


class TestWellfoundAdapter:
    def test_maps_rows_and_drops_incomplete(self, mocker):
        rows = [
            {"title": "Backend Engineer", "company": "hidden", "location": "Bangalore",
             "url": "https://wellfound.com/jobs/1", "job_type": "Full-time",
             "published": datetime(2026, 6, 1, tzinfo=timezone.utc)},
            {"title": "", "url": "https://wellfound.com/jobs/2"},   # dropped: no title
        ]
        mocker.patch("src.sources.wellfound.fetch_wellfound", return_value=rows)

        jobs = WellfoundAdapter().fetch()

        assert len(jobs) == 1
        j = jobs[0]
        assert j.title == "Backend Engineer"
        assert j.company == ""                 # Wellfound hides company in search
        assert j.source == "wellfound.com"
        assert j.source_tag == "wellfound:browser"
        assert j.published.year == 2026

    def test_contract(self):
        a = WellfoundAdapter()
        assert (a.name, a.needs_enrichment, a.source_scoped) == ("wellfound", False, True)


class TestNaukriAdapter:
    def test_parses_relative_posted_date(self, mocker):
        rows = [{"title": "Full Stack Developer", "company": "Acme", "location": "Pune",
                 "exp": "2-4 yrs", "url": "https://naukri.com/j/1", "published": "3 Days Ago"}]
        mocker.patch("src.sources.naukri.fetch_naukri", return_value=rows)

        jobs = NaukriAdapter().fetch()

        assert len(jobs) == 1
        assert jobs[0].source == "naukri.com"
        assert jobs[0].experience == "2-4 yrs"
        assert jobs[0].published is not None    # "3 Days Ago" -> real datetime


class TestNicheAdapter:
    def test_maps_and_tags_by_source(self, mocker):
        rows = [{"title": "Python Developer", "company": "Acme", "location": "Remote",
                 "url": "https://unstop.com/j1", "exp": "Entry-level",
                 "published": "2026-06-01T00:00:00", "src": "unstop"}]
        fake = {"unstop": lambda s, **k: rows,
                "cutshort": lambda s, **k: [],
                "internshala": lambda s, **k: []}
        mocker.patch("src.sources.niche.FETCHERS", fake)
        mocker.patch("src.sources.niche._session", return_value=None)

        jobs = NicheAdapter().fetch()

        assert len(jobs) == 1
        assert jobs[0].source == "unstop.com"
        assert jobs[0].source_tag == "niche:unstop"
        assert jobs[0].published is not None    # ISO parsed

    def test_deduplicates_within_batch(self, mocker):
        rows = [{"title": "A", "url": "https://x/1", "src": "unstop"},
                {"title": "B", "url": "https://x/1", "src": "unstop"}]  # same url
        mocker.patch("src.sources.niche.FETCHERS",
                     {"unstop": lambda s, **k: rows, "cutshort": lambda s, **k: [],
                      "internshala": lambda s, **k: []})
        mocker.patch("src.sources.niche._session", return_value=None)

        jobs = NicheAdapter(sources=["unstop"]).fetch()

        assert len(jobs) == 1


class _FakeDF:
    """Minimal DataFrame stand-in (len + iterrows over dict rows) so the jobspy
    adapter test doesn't need pandas installed."""
    def __init__(self, rows):
        self._rows = rows

    def __len__(self):
        return len(self._rows)

    def iterrows(self):
        for i, r in enumerate(self._rows):
            yield i, r


class TestJobSpyAdapter:
    def test_maps_dataframe_rows(self, mocker):
        import sys
        import types
        df = _FakeDF([{
            "job_url": "https://indeed.com/j1", "title": "Data Scientist", "site": "indeed",
            "company": "Acme", "location": "Bengaluru, India", "description": "python ml",
            "date_posted": "2026-06-01", "job_type": "fulltime",
        }])
        # Inject a fake `jobspy` module so the test doesn't need python-jobspy/pandas installed
        fake_jobspy = types.ModuleType("jobspy")
        fake_jobspy.scrape_jobs = lambda **kwargs: df
        mocker.patch.dict(sys.modules, {"jobspy": fake_jobspy})

        jobs = JobSpyAdapter(sites=["indeed"], locations=["India"]).fetch()

        # 8 category terms x 1 location all return the same row -> deduped to 1
        assert len(jobs) == 1
        j = jobs[0]
        assert j.title == "Data Scientist"
        assert j.source == "indeed.com"
        assert "python ml" in j.extra
        assert j.published is not None


class TestAtsAdapter:
    def test_maps_board_jobs(self, mocker):
        # the registry serves DUE boards (id "{code}:{slug}"); the adapter fetches them
        due = [{"id": "gh:acme", "slug": "acme", "company_name": "Acme",
                "board_url": "https://boards.greenhouse.io/acme"}]
        mocker.patch("src.registry.boards.get_due_boards", return_value=due)
        rec = mocker.patch("src.registry.boards.record_board_results")
        jobs_data = [{"title": "Backend Engineer", "location": "Bengaluru, India",
                      "url": "https://boards.greenhouse.io/acme/jobs/1",
                      "job_type": "Full-time", "published": datetime(2026, 6, 1, tzinfo=timezone.utc)}]
        mocker.patch.dict("src.sources.ats.FETCHERS",
                          {"gh": lambda slug, etag=None: ("Acme Corp", jobs_data, None)})

        jobs = AtsAdapter().fetch()

        assert len(jobs) == 1
        j = jobs[0]
        assert j.company == "Acme Corp"
        assert j.source == "greenhouse.io"
        assert j.source_tag == "https://boards.greenhouse.io/acme"
        assert j.published.year == 2026
        rec.assert_called_once()   # per-board outcome recorded back to the registry

    def test_no_due_boards_returns_empty(self, mocker):
        mocker.patch("src.registry.boards.get_due_boards", return_value=[])
        assert AtsAdapter().fetch() == []


class TestWorkdayAdapter:
    def test_maps_board_jobs_and_parses_date(self, mocker):
        due = [{"id": "acme/External", "host": "acme.wd1.myworkdayjobs.com",
                "tenant": "acme", "site": "External", "company_name": "Acme"}]
        mocker.patch("src.registry.boards.get_due_boards", return_value=due)
        mocker.patch("src.registry.boards.record_board_results")
        mocker.patch("src.sources.workday._sess", return_value=None)
        rows = [{"title": "Data Engineer", "location": "Hyderabad, India",
                 "url": "https://acme.wd1.myworkdayjobs.com/External/job/1",
                 "posted": "Posted 2 Days Ago"}]
        mocker.patch("src.sources.workday._fetch", return_value=(rows, 1))

        jobs = WorkdayAdapter().fetch()

        assert len(jobs) == 1
        j = jobs[0]
        assert j.company == "Acme"
        assert j.source == "myworkdayjobs.com"
        assert j.source_tag == "acme.wd1.myworkdayjobs.com"
        assert j.published is not None    # "Posted 2 Days Ago" -> real datetime


@pytest.mark.parametrize("adapter", [
    WellfoundAdapter(), NaukriAdapter(), NicheAdapter(), JobSpyAdapter(),
    AtsAdapter(), WorkdayAdapter(),
])
def test_adapters_satisfy_protocol(adapter):
    assert isinstance(adapter, SourceAdapter)
    assert isinstance(adapter.name, str)
