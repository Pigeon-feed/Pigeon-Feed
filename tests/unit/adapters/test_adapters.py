"""Characterization tests for the source adapters (Stage C).

Each adapter's underlying fetcher is mocked with sample rows; we assert the
fetch()->[RawJob] mapping (fields, source tagging, date normalization). No network,
no browser, no DB.
"""
from datetime import datetime, timezone

import pytest

from src.jobs.adapters.base import RawJob, SourceAdapter
from src.jobs.adapters.wellfound import WellfoundAdapter
from src.jobs.adapters.naukri import NaukriAdapter
from src.jobs.adapters.niche import NicheAdapter
from src.jobs.adapters.jobspy import JobSpyAdapter


class TestWellfoundAdapter:
    def test_maps_rows_and_drops_incomplete(self, mocker):
        rows = [
            {"title": "Backend Engineer", "company": "hidden", "location": "Bangalore",
             "url": "https://wellfound.com/jobs/1", "job_type": "Full-time",
             "published": datetime(2026, 6, 1, tzinfo=timezone.utc)},
            {"title": "", "url": "https://wellfound.com/jobs/2"},   # dropped: no title
        ]
        mocker.patch("src.services.wellfound_browser.fetch_wellfound", return_value=rows)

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
        mocker.patch("src.services.naukri_browser.fetch_naukri", return_value=rows)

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
        mocker.patch("src.services.niche_ingester.FETCHERS", fake)
        mocker.patch("src.services.niche_ingester._session", return_value=None)

        jobs = NicheAdapter().fetch()

        assert len(jobs) == 1
        assert jobs[0].source == "unstop.com"
        assert jobs[0].source_tag == "niche:unstop"
        assert jobs[0].published is not None    # ISO parsed

    def test_deduplicates_within_batch(self, mocker):
        rows = [{"title": "A", "url": "https://x/1", "src": "unstop"},
                {"title": "B", "url": "https://x/1", "src": "unstop"}]  # same url
        mocker.patch("src.services.niche_ingester.FETCHERS",
                     {"unstop": lambda s, **k: rows, "cutshort": lambda s, **k: [],
                      "internshala": lambda s, **k: []})
        mocker.patch("src.services.niche_ingester._session", return_value=None)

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


@pytest.mark.parametrize("adapter", [
    WellfoundAdapter(), NaukriAdapter(), NicheAdapter(), JobSpyAdapter(),
])
def test_adapters_satisfy_protocol(adapter):
    assert isinstance(adapter, SourceAdapter)
    assert isinstance(adapter.name, str)
