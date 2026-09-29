"""Characterization tests for the source adapters (Stage C).

Each adapter's underlying fetcher is mocked with sample rows; we assert the
fetch()->[RawJob] mapping (fields, source tagging, date normalization). No network,
no browser, no DB.
"""
import json
from datetime import datetime, timezone

import pytest

from src.adapters.base import RawJob, SourceAdapter
from src.adapters.wellfound import WellfoundAdapter
from src.adapters.niche import NicheAdapter
from src.adapters.jobspy import JobSpyAdapter
from src.adapters.ats import AtsAdapter
from src.adapters.workday import WorkdayAdapter


class TestWellfoundAdapter:
    def test_maps_rows_and_drops_incomplete(self, mocker):
        rows = [
            {"id": "1", "title": "Backend Engineer", "company": "Acme",
             "location": "Bangalore", "url": "https://wellfound.com/jobs/1-backend",
             "job_type": None, "published": datetime(2026, 6, 1, tzinfo=timezone.utc),
             "url_hash": "h1", "role_evidence_raw": "Build payment APIs.",
             "role_evidence_source": "wellfound_description"},
            {"title": "", "url": "https://wellfound.com/jobs/2"},   # dropped: no title
        ]
        session = mocker.Mock()
        mocker.patch("src.sources.wellfound._session", return_value=session)
        mocker.patch("src.registry.source_catalogs.wellfound_page_count", return_value=1)
        mocker.patch("src.sources.wellfound.fetch_target", return_value=(rows, {
            "rows_seen": 2, "new_rows": 2, "next_continuation": None,
            "terminal_reason": "page_count_exhausted", "reported_page_count": 1,
        }))
        item = {"root_target_id": "wellfound:broad:india:1", "work_id": "work:1",
                "kind": "broad", "slug": "india", "query_kind": "country_backbone",
                "vocabulary_version": "v1", "continuation": {"page": 1}}

        jobs = WellfoundAdapter(claimed_scan_work=item, claim_owner="owner").fetch()

        assert len(jobs) == 1
        j = jobs[0]
        assert j.title == "Backend Engineer"
        assert j.company == "Acme"
        assert j.source == "wellfound.com"
        assert j.source_tag == "wellfound:apollo"
        assert j.published.year == 2026
        assert j.job_type is None
        assert j.role_evidence_raw == "Build payment APIs."
        session.close.assert_called_once()

    def test_contract(self):
        a = WellfoundAdapter()
        assert (a.name, a.needs_enrichment) == ("wellfound", False)


# NaukriAdapter was DELETED 2026-08-08. Naukri was its own headed-browser source that had never
# returned a row; it now runs inside the JobSpy tier through src/sources/naukri.py, which is
# covered by tests/unit/sources/test_naukri_source.py. The one thing worth pinning here is that
# it does not come back as a second, duplicate source.
def test_naukri_is_not_a_separate_source_any_more():
    """Two Naukri sources would fetch the same board twice through the same phones."""
    from src.orchestrator import SOURCES_BY_NAME
    assert "naukri" not in SOURCES_BY_NAME
    assert "jobspy" in SOURCES_BY_NAME


class TestNicheAdapter:
    """The adapter now drains a bounded slice of the SQLite listing queue rather than walking
    the listings; its behaviour is covered in depth in test_niche_adapter.py. What is pinned
    here is the row -> RawJob mapping that the rest of the pipeline depends on."""

    def test_maps_and_tags_by_source(self, mocker, tmp_path, monkeypatch):
        from src.config import Config
        from src.registry import db as rdb
        monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "l.db"), raising=False)
        rdb.reset()

        rows = [{"title": "Python Developer", "company": "Acme", "location": "Remote",
                 "url": "https://unstop.com/j1", "exp": "Entry-level",
                 "published": "2026-06-01T00:00:00", "src": "unstop",
                 "url_hash": "h1"}]
        target = {"id": "unstop:jobs::1", "source": "unstop", "kind": "jobs", "slug": "",
                  "page": 1, "poll_tier": "fast", "floor_tier": "fast"}
        mocker.patch("src.registry.listings.get_due_targets", return_value=[target])
        mocker.patch("src.sources.niche.fetch_target", return_value=(
            rows, [], {"ok": True, "exhausted": False, "full_slate": False,
                       "rows_seen": 1, "new_rows": 1}))
        mocker.patch("src.sources.niche._session", return_value=None)

        jobs = NicheAdapter(detail_budget=0).fetch()

        assert len(jobs) == 1
        assert jobs[0].source == "unstop.com"
        assert jobs[0].source_tag == "niche:unstop"
        assert jobs[0].published is not None    # ISO parsed

    def test_duplicate_urls_within_a_page_collapse(self, tmp_path, monkeypatch):
        """`fresh` is a set, so a URL repeated on one page would pass the cache check twice."""
        from src.sources.niche import fetch_target, _job_id
        dupe = {"headline": "A", "publicUrl": "https://cutshort.io/j/1",
                "companyDetails": {"name": "Acme"}, "locations": ["Pune"],
                "expRange": {"min": 1}, "allSkills": [],
                "_id": f"{int(datetime.now(timezone.utc).timestamp()):08x}" + "0" * 16,
                "jobFactSummary": {"postedDate": datetime.now(timezone.utc).isoformat()},
                "sanitizedComment": "Build APIs."}

        class _R:
            status_code = 200
            text = ""
            def json(self):
                return {"p": {"jobs": [dupe, dict(dupe)]}}

        class _S:
            def get(self, url, timeout=None, **kw):
                return _R()

        rows, deferred, meta = fetch_target(
            _S(), {"id": "cutshort:skill:python:1", "source": "cutshort", "kind": "skill",
                   "slug": "python", "page": 1, "poll_tier": "fast", "floor_tier": "fast"},
            lambda hs: set(hs))
        assert meta["rows_seen"] == 2
        assert deferred == [] and len(rows) == 1, "the same URL is emitted once"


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
    """The adapter is queue-backed now; its behaviour is covered in depth in
    test_jobspy_adapter.py. What is pinned here is the row -> RawJob mapping the rest of the
    pipeline depends on."""

    def test_maps_a_scraped_row(self, mocker, tmp_path, monkeypatch):
        from src.config import Config
        from src.registry import db as rdb
        monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "l.db"), raising=False)
        rdb.reset()

        row = {"title": "Data Scientist", "url": "https://indeed.com/j1", "company": "Acme",
               "location": "Bengaluru, India", "job_type": "fulltime",
               "published": "2026-06-01", "extra": "python ml", "src": "indeed",
               "source_tag": "jobspy:indeed:India", "url_hash": "h1"}
        target = {"id": "jobspy:indeed:x:1", "source": "jobspy", "kind": "indeed",
                  "slug": "data scientist|India", "page": 1,
                  "poll_tier": "fast", "floor_tier": "fast"}
        mocker.patch("src.registry.listings.get_due_targets", return_value=[target])
        mocker.patch("src.sources.jobspy.fetch_target", return_value=(
            [row], {"verdict": "ok", "rows_seen": 1, "new_rows": 1, "blocked_reason": ""}))

        jobs = JobSpyAdapter(max_targets=1, proxied_per_tick=0).fetch()

        assert len(jobs) == 1
        j = jobs[0]
        assert j.title == "Data Scientist"
        assert j.source == "indeed.com"          # site -> job domain
        assert j.source_tag == "jobspy:indeed:India"
        assert "python ml" in j.extra
        assert j.published is not None           # a real date, never now()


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

    def test_unscoped_304_is_rejected_and_clears_stale_validator(self, mocker):
        from src.sources.ats import AtsFetchResult
        due = [{"id": "gh:acme", "slug": "acme", "etag": "old",
                "last_success_at": 123, "india_count": 4, "total_count": 8}]
        mocker.patch("src.registry.boards.get_due_boards", return_value=due)
        rec = mocker.patch("src.registry.boards.record_board_results")
        mocker.patch.dict("src.sources.ats.FETCHERS", {
            "gh": lambda *a, **k: AtsFetchResult("Acme", [], "old", "not_modified")
        })
        assert AtsAdapter().fetch() == []
        result = rec.call_args.args[1][0]
        assert result["outcome"] == "failed" and result["failure_kind"] == "schema"
        assert result["etag"] == ""


def test_smartrecruiters_534_rows_become_six_restart_safe_pages_and_detail_units(
        tmp_path, monkeypatch):
    import time
    from src.config import Config
    from src.registry import board_scans, db as rdb, detail_work
    from src.sources.ats import AtsFetchResult, FETCHERS

    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "sr-pages.db"))
    rdb.reset()
    conn = rdb.connect()
    conn.execute(
        "INSERT INTO ats_boards(id,ats,slug,company_name,next_poll_at,source) "
        "VALUES('sr:large','sr','large','Large',0,'test')")
    conn.commit()
    board = dict(conn.execute(
        "SELECT * FROM ats_boards WHERE id='sr:large'").fetchone())
    now = int(time.time())
    board_scans.start("ats", board, provider="ats:sr", now=now)
    offsets = []

    def page(slug, etag=None, *, start_offset=0, max_pages_override=None,
             known_total=None):
        offsets.append(start_offset)
        count = max(0, min(100, 534 - start_offset))
        jobs = [{"id": f"p{start_offset + i}", "title": "Software Engineer",
                 "location": "Bengaluru, India",
                 "url": f"https://jobs.smartrecruiters.com/large/p{start_offset + i}",
                 "published": datetime.now(timezone.utc),
                 "source_posted_value": datetime.now(timezone.utc).isoformat(),
                 "publication_precision": "exact",
                 "publication_provenance": "smartrecruiters.releasedDate",
                 "_detail_spec": {"provider": "smartrecruiters", "slug": "large",
                                  "id": f"p{start_offset + i}"}}
                for i in range(count)]
        next_offset = start_offset + count if start_offset + count < 534 else None
        return AtsFetchResult(
            "Large", jobs, "v2" if start_offset == 0 else etag, "changed",
            metadata={"visited_rows": count, "reported_total": 534,
                      "next_offset": next_offset, "terminal": next_offset is None})

    monkeypatch.setitem(FETCHERS, "sr", page)
    monkeypatch.setattr(
        "src.database.db.Database.filter_detail_candidates",
        lambda self, rows: {row["source_listing_key"] for row in rows})

    for index in range(6):
        work = board_scans.claim("ats", 1, owner="worker", now=now + index)[0]
        adapter = AtsAdapter(
            claimed_scan_work=work, claim_owner="worker", drain_details=False)
        assert adapter.fetch() == []
        adapter.commit({})

    assert offsets == [0, 100, 200, 300, 400, 500]
    assert detail_work.counts("ats") == {"pending": 534}
    generation = conn.execute(
        "SELECT state,pages_completed,rows_seen FROM board_scan_generations"
    ).fetchone()
    assert tuple(generation) == ("complete", 6, 534)
    rdb.reset()


class TestWorkdayAdapter:
    def test_maps_board_jobs_and_parses_date(self, mocker, tmp_path, monkeypatch):
        from src.config import Config
        from src.registry import db as rdb
        monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "workday-map.db"))
        rdb.reset()
        due = [{"id": "acme/External", "host": "acme.wd1.myworkdayjobs.com",
                "tenant": "acme", "site": "External", "company_name": "Acme"}]
        mocker.patch("src.registry.boards.get_due_boards", return_value=due)
        mocker.patch("src.registry.boards.record_board_results")
        mocker.patch("src.sources.workday._sess", return_value=None)
        rows = [{"title": "Data Engineer", "location": "Hyderabad, India",
                 "url": "https://acme.wd1.myworkdayjobs.com/External/job/1",
                 "posted": "Posted 2 Hours Ago", "_externalPath": "/job/1"}]
        mocker.patch("src.sources.workday._fetch", return_value=(rows, 1))
        mocker.patch("src.sources.workday.fetch_workday_jd_detail", return_value={
            "published": datetime.now(timezone.utc).isoformat(),
            "role_evidence_raw": "Build data pipelines.",
            "role_evidence_source": "workday_description"})

        jobs = WorkdayAdapter().fetch()

        assert len(jobs) == 1
        j = jobs[0]
        assert j.company == "Acme"
        assert j.source == "myworkdayjobs.com"
        assert j.source_tag == "acme.wd1.myworkdayjobs.com"
        assert j.published is not None

    def test_dormant_unchanged_listing_skips_detail_fetch(self, mocker):
        import hashlib
        from src.registry.contracts import INDIA_CLASSIFICATION_VERSION
        url = "https://acme.wd1.myworkdayjobs.com/External/job/1"
        fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()
        due = [{"id": "acme/External", "host": "acme.wd1.myworkdayjobs.com",
                "tenant": "acme", "site": "External", "company_name": "Acme",
                "poll_tier": "dormant", "snapshot_fingerprint": fingerprint,
                "classification_version": INDIA_CLASSIFICATION_VERSION,
                "india_count": 1, "total_count": 1}]
        mocker.patch("src.registry.boards.get_due_boards", return_value=due)
        rec = mocker.patch("src.registry.boards.record_board_results")
        mocker.patch("src.sources.workday._fetch", return_value=([{
            "title": "Data Engineer", "location": "Hyderabad, India", "url": url,
            "posted": "Posted 2 Days Ago", "_externalPath": "/job/1",
        }], 1))
        details = mocker.patch("src.sources.workday.fetch_workday_jd_detail")
        assert WorkdayAdapter().fetch() == []
        details.assert_not_called()
        assert rec.call_args.args[1][0]["outcome"] == "not_modified"


@pytest.mark.parametrize("adapter", [
    WellfoundAdapter(), NicheAdapter(), JobSpyAdapter(),
    AtsAdapter(), WorkdayAdapter(),
])
def test_adapters_satisfy_protocol(adapter):
    assert isinstance(adapter, SourceAdapter)
    assert isinstance(adapter.name, str)


def _lever_registry(tmp_path, monkeypatch, name):
    from src.config import Config
    from src.registry import db as rdb
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / name))
    rdb.reset()
    conn = rdb.connect()
    conn.execute(
        "INSERT INTO ats_boards(id,ats,slug,company_name,next_poll_at,source) "
        "VALUES('lv:large','lv','large','Large',0,'test')")
    conn.commit()
    return conn


def test_lever_pages_through_a_restart_safe_generation_with_streaming_filter(
        tmp_path, monkeypatch):
    """Lever's code is "lv"; the adapter compared against "le", so this path never ran."""
    import time
    from src.config import Config
    from src.registry import board_scans, db as rdb
    from src.sources.ats import AtsFetchResult, FETCHERS

    monkeypatch.setattr(Config, "DISPATCH_LEVER_PAGED", True, raising=False)
    conn = _lever_registry(tmp_path, monkeypatch, "lv-pages.db")
    board = dict(conn.execute("SELECT * FROM ats_boards WHERE id='lv:large'").fetchone())
    now = int(time.time())
    board_scans.start("ats", board, provider="ats:lv", now=now)
    calls = []
    total = 612

    def page(slug, etag=None, retain=None, *, start_offset=0, page_size=None,
             max_pages=None):
        calls.append({"offset": start_offset, "page_size": page_size,
                      "max_pages": max_pages, "streamed": retain is not None})
        size = int(page_size or 250)
        count = max(0, min(size, total - start_offset))
        jobs = []
        for i in range(count):
            n = start_offset + i
            job = {"id": f"p{n}", "title": "Software Engineer",
                   "location": "Bengaluru, India" if n % 2 == 0 else "Berlin, Germany",
                   "url": f"https://jobs.lever.co/large/p{n}",
                   "published": datetime.now(timezone.utc),
                   "source_posted_value": datetime.now(timezone.utc).isoformat(),
                   "publication_precision": "exact",
                   "publication_provenance": "lever.createdAt"}
            if retain is None or retain(job):
                jobs.append(job)
        next_offset = start_offset + count if start_offset + count < total else None
        return AtsFetchResult(
            "Large", jobs, "v2", "changed",
            metadata={"visited_rows": count, "next_offset": next_offset,
                      "next_page_size": size, "terminal": next_offset is None})

    monkeypatch.setitem(FETCHERS, "lv", page)
    monkeypatch.setattr(
        "src.database.db.Database.filter_detail_candidates",
        lambda self, rows: {row["source_listing_key"] for row in rows})
    for index in range(3):
        work = board_scans.claim("ats", 1, owner="worker", now=now + index)[0]
        adapter = AtsAdapter(claimed_scan_work=work, claim_owner="worker",
                             drain_details=False)
        adapter.fetch()
        adapter.commit({})

    assert [call["offset"] for call in calls] == [0, 250, 500]
    assert all(call["max_pages"] == 1 and call["streamed"] for call in calls)
    assert [call["page_size"] for call in calls][1:] == [250, 250]
    generation = conn.execute(
        "SELECT state,pages_completed,rows_seen FROM board_scan_generations").fetchone()
    assert tuple(generation) == ("complete", 3, total)
    rdb.reset()


def test_lever_kill_switch_keeps_the_one_unit_path(tmp_path, monkeypatch):
    from src.config import Config
    from src.registry import db as rdb
    from src.sources.ats import AtsFetchResult, FETCHERS

    monkeypatch.setattr(Config, "DISPATCH_LEVER_PAGED", False, raising=False)
    _lever_registry(tmp_path, monkeypatch, "lv-off.db")
    calls = []

    def whole(slug, etag=None, retain=None, **kwargs):
        calls.append({"kwargs": kwargs, "streamed": retain is not None})
        return AtsFetchResult("Large", [], "v1", "changed", metadata={})
    monkeypatch.setitem(FETCHERS, "lv", whole)
    board = dict(rdb.connect().execute("SELECT * FROM ats_boards").fetchone())
    AtsAdapter(claimed_boards=[board], claim_owner="w", drain_details=False).fetch()
    assert calls == [{"kwargs": {}, "streamed": False}]
    rdb.reset()


def test_dispatcher_claims_lever_as_a_page_unit_only_when_enabled(tmp_path, monkeypatch):
    from src.config import Config
    from src.dispatch.continuous import ContinuousDispatcher, ByteBudget
    from src.registry import db as rdb
    from collections import defaultdict
    import threading

    def dispatcher():
        dispatch = ContinuousDispatcher.__new__(ContinuousDispatcher)
        dispatch.owner = "w"
        dispatch._board_fetch_errors = {}
        dispatch._futures, dispatch._inflight = {}, defaultdict(int)
        dispatch.bytes, dispatch._lanes = ByteBudget(32 * 1024 * 1024), []
        dispatch.stop_event, dispatch._last_no_attempt = threading.Event(), {}
        return dispatch

    monkeypatch.setattr(Config, "DISPATCH_LEVER_PAGED", True, raising=False)
    _lever_registry(tmp_path, monkeypatch, "lv-dispatch.db")
    unit = dispatcher()._claim_board("ats")
    assert unit.route_key == "ats:lv" and unit.expire_at is not None      # a page unit
    assert unit.adapter.claimed_scan_work is not None
    unit.release()
    rdb.reset()

    monkeypatch.setattr(Config, "DISPATCH_LEVER_PAGED", False, raising=False)
    _lever_registry(tmp_path, monkeypatch, "lv-dispatch-off.db")
    unit = dispatcher()._claim_board("ats")
    assert unit.route_key == "ats:lv" and unit.expire_at is None          # a whole-board unit
    assert unit.adapter.claimed_scan_work is None
    unit.release()
    rdb.reset()


def test_ats_archives_the_foreign_rows_it_drops(mocker, monkeypatch):
    """ARCHIVE_ENABLED: rows the ATS India gate drops never reach the pipeline, so the adapter
    hands them to the archive -- both the streamed (Ashby/Lever) and the plain path."""
    from src.config import Config
    from src.pipeline.identity import native_key
    monkeypatch.setattr(Config, "ARCHIVE_ENABLED", True, raising=False)
    archived = []
    mocker.patch("src.archive.record_board_rows",
                 side_effect=lambda rows, **kw: archived.extend(
                     (key, row["title"], kw["stage"], kw["source"], kw["decision"])
                     for key, row in rows))
    due = [{"id": "gh:acme", "slug": "acme", "company_name": "Acme"},
           {"id": "as:beta", "slug": "beta", "company_name": "Beta"}]
    mocker.patch("src.registry.boards.get_due_boards", return_value=due)
    mocker.patch("src.registry.boards.record_board_results")
    india = {"id": "1", "title": "Backend Engineer", "location": "Bengaluru, India",
             "url": "https://boards.greenhouse.io/acme/jobs/1"}
    london = {"id": "2", "title": "Sales Lead", "location": "London, United Kingdom",
              "url": "https://boards.greenhouse.io/acme/jobs/2"}
    berlin = {"id": "3", "title": "Designer", "location": "Berlin, Germany",
              "url": "https://jobs.ashbyhq.com/beta/3"}

    def ashby(slug, etag=None, retain=None):
        return ("Beta", [row for row in [berlin] if retain(row)], None)

    mocker.patch.dict("src.sources.ats.FETCHERS", {
        "gh": lambda slug, etag=None: ("Acme", [india, london], None), "as": ashby})

    jobs = AtsAdapter().fetch()

    assert [j.title for j in jobs] == ["Backend Engineer"]
    assert sorted(archived) == sorted([
        (native_key("greenhouse.io", "gh:acme", "2"), "Sales Lead", "ats_board",
         "greenhouse.io", "non_india"),
        (native_key("ashbyhq.com", "as:beta", "3"), "Designer", "ats_board",
         "ashbyhq.com", "non_india"),
    ])
