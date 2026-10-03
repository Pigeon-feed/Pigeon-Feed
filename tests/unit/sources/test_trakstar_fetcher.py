"""Trakstar Hire (`tk`) in src.sources.ats: the RSS feed fetcher.

The feed shape is copied from live tenants (2026-10-03: Whatfix, Exotel, Lattice, Adidev,
ALICE + OLIVIA). What a single tenant can never show, and is pinned here:

  1. the date is an India calendar date for every tenant (midnight `+0530`), read as written;
  2. the country is a NAME, and it is empty on some rows, where the city text decides;
  3. the feed is the whole board, also past the 100 rows the careers page shows;
  4. a broken read is never an empty board.

No network is touched.
"""
from datetime import datetime, timezone
from xml.sax.saxutils import escape

import pytest

from src.sources import ats

SLUG = "whatfix101"
FEED_URL = "https://whatfix101.hire.trakstar.com/jobfeeds/whatfix101"


def _item(code="fk0zl6i", title="Digital Adoption Consultant", city="Bengaluru",
          state="Karnataka", country="India", pub="Thu, 01 Oct 2026 00:00:00 +0530",
          position="full_time", description=None):
    description = description if description is not None else (
        f'<h2 id="job_meta"><p>Location: {city},{state},{country} </p></h2>'
        '<div id="job_description"><p>You will run adoption programmes. '
        '5+ years of experience in SaaS.</p></div>')
    return (f"<item><title>{escape(title)}</title>"
            f"<link>http://{SLUG}.hire.trakstar.com/jobs/{code}</link>"
            f"<description>{escape(description)}</description>"
            f"<pubDate>{pub}</pubDate>"
            f"<guid>http://{SLUG}.hire.trakstar.com/jobs/{code}</guid>"
            f"<job:locationCity>{escape(city)}</job:locationCity>"
            f"<job:locationState>{escape(state)}</job:locationState>"
            f"<job:locationCountry>{escape(country)}</job:locationCountry>"
            f"<job:closeDte></job:closeDte><job:positionType>{position}</job:positionType>"
            f"<job:team>GCSS</job:team></item>")


def _feed(*items, title="Jobs at Whatfix"):
    return ('<?xml version="1.0" encoding="utf-8"?>\n<rss version="2.0" '
            'xmlns:atom="http://www.w3.org/2005/Atom"><channel '
            'xmlns:job="https://recruiterbox.com/rss/job/">'
            f"<title>{escape(title)}</title><link>http://recruiterbox.com/jobfeeds/{SLUG}</link>"
            "<description>Current open positions</description>"
            + "".join(items) + "</channel></rss>")


@pytest.fixture
def feed(monkeypatch):
    calls = []

    def make(answer):
        def _get_text_typed(url, *, headers=None, timeout=20):
            calls.append(url)
            if isinstance(answer, tuple):
                return answer
            return answer, "changed", None, None
        monkeypatch.setattr(ats, "_get_text_typed", _get_text_typed)
        return calls
    return make


class TestRequest:
    def test_the_board_is_the_tenants_rss_feed(self, feed):
        calls = feed(_feed(_item()))
        ats.fetch_trakstar(SLUG)
        assert calls == [FEED_URL]

    def test_the_whole_board_comes_from_one_request(self, feed):
        """Measured on Adidev: 133 items in the feed, 100 on the careers page."""
        calls = feed(_feed(*[_item(code=f"fk{i:05d}", title=f"Engineer {i}") for i in range(133)]))
        result = ats.fetch_trakstar(SLUG)
        assert len(calls) == 1 and len(result.jobs) == 133
        assert result.outcome == "changed" and result.metadata is None


class TestRow:
    def test_a_feed_item_becomes_a_complete_row(self, feed):
        feed(_feed(_item()))
        company, jobs, etag = ats.fetch_trakstar(SLUG)
        job = jobs[0]
        assert company == "Whatfix" and etag is None
        assert job["id"] == "fk0zl6i"
        assert job["title"] == "Digital Adoption Consultant"
        assert job["url"] == "https://whatfix101.hire.trakstar.com/jobs/fk0zl6i/"
        assert job["location"] == "Bengaluru, Karnataka, India"
        assert job["structured_places"] == [
            {"city": "Bengaluru", "state": "Karnataka", "country": "India"}]
        assert job["job_type"] == "full_time" and job["work_mode"] is None
        assert "run adoption programmes" in job["role_evidence_raw"]
        assert job["role_evidence_source"] == "trakstar_description"
        assert "_detail_spec" not in job                 # the feed carries the description

    def test_the_date_is_the_india_calendar_date_as_written(self, feed):
        """Every tenant writes midnight +0530, also a New York one. Converting it to UTC would
        move every job one day back and halve its delivery window."""
        feed(_feed(_item(pub="Thu, 01 Oct 2026 00:00:00 +0530")))
        job = ats.fetch_trakstar(SLUG).jobs[0]
        assert job["published"] == datetime(2026, 10, 1, tzinfo=timezone.utc)
        assert job["source_posted_value"] == "Thu, 01 Oct 2026 00:00:00 +0530"
        assert job["publication_precision"] == "day"
        assert job["publication_provenance"] == "trakstar.rss_pubDate"

    @pytest.mark.parametrize("pub", ["", "yesterday", "Thu, 31 Feb 2026 00:00:00 +0530"])
    def test_a_missing_or_broken_date_is_no_date_never_now(self, feed, pub):
        feed(_feed(_item(pub=pub)))
        job = ats.fetch_trakstar(SLUG).jobs[0]
        assert job["published"] is None and job["source_posted_value"] is None

    def test_a_row_with_no_country_keeps_its_city_text(self, feed):
        """Measured on Exotel: 5 of 31 rows, e.g. `Bengaluru/Gurugram` with no state or country."""
        feed(_feed(_item(city="Bengaluru/Gurugram", state="", country="")))
        job = ats.fetch_trakstar(SLUG).jobs[0]
        assert job["location"] == "Bengaluru/Gurugram"
        assert job["structured_places"] == [{"city": "Bengaluru/Gurugram"}]

    def test_a_remote_city_is_remote_work(self, feed):
        feed(_feed(_item(city="Remote", state="", country="")))
        assert ats.fetch_trakstar(SLUG).jobs[0]["work_mode"] == "remote"

    def test_a_row_with_no_place_at_all(self, feed):
        feed(_feed(_item(city="", state="", country="")))
        job = ats.fetch_trakstar(SLUG).jobs[0]
        assert job["location"] == "" and job["structured_places"] == []

    def test_an_item_without_a_job_link_gets_no_url(self, feed):
        text = _feed(_item()).replace("/jobs/fk0zl6i", "/careers")
        feed(text)
        job = ats.fetch_trakstar(SLUG).jobs[0]
        assert job["id"] is None and job["url"] == ""

    def test_a_feed_without_a_company_title_leaves_the_name_to_the_catalog(self, feed):
        feed(_feed(_item(), title=""))
        assert ats.fetch_trakstar(SLUG).company == ""


class TestTheGateReadsTheRow:
    def _verdict(self, feed, **item):
        from src.pipeline.location_contract import parse_location
        feed(_feed(_item(**item)))
        job = ats.fetch_trakstar(SLUG).jobs[0]
        return parse_location(job["location"], structured_places=job["structured_places"],
                              work_mode=job["work_mode"],
                              detail_text=job["role_evidence_raw"]).india_eligibility

    def test_a_country_name_decides(self, feed):
        assert self._verdict(feed) == "eligible"
        assert self._verdict(feed, city="Chicago", state="IL",
                             country="United States") == "ineligible"

    def test_the_city_text_decides_when_the_country_is_empty(self, feed):
        assert self._verdict(feed, city="Bengaluru/Gurugram", state="", country="") == "eligible"
        assert self._verdict(feed, city="Gurgaon", state="", country="") == "eligible"

    def test_the_freshness_policy_is_the_48_hour_day_policy(self, feed):
        from types import SimpleNamespace
        from src.pipeline.freshness import evaluate
        today = datetime.now(timezone.utc).strftime("%a, %d %b %Y 00:00:00 +0530")
        feed(_feed(_item(pub=today)))
        job = ats.fetch_trakstar(SLUG).jobs[0]
        facts = evaluate(SimpleNamespace(source="trakstar.com", url=job["url"], **{
            key: job[key] for key in ("published", "source_posted_value",
                                      "publication_precision", "publication_provenance")}))
        assert facts.decision == "fresh" and facts.freshness_policy == "ats-calendar-day-48h"


class TestHealthVerdict:
    def test_a_tenant_with_no_openings_is_an_empty_success(self, feed):
        feed(_feed())
        result = ats.fetch_trakstar(SLUG)
        assert result.outcome == "changed" and result.jobs == []

    @pytest.mark.parametrize("body", [
        "<html><body>Careers</body></html>",
        "not xml at all",
        '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>',
        '<?xml version="1.0"?><rss version="2.0"></rss>',
    ])
    def test_an_answer_that_is_not_the_feed_is_a_broken_read(self, feed, body):
        feed(body)
        result = ats.fetch_trakstar(SLUG)
        assert result.outcome == "failed" and result.failure_kind == "schema"

    @pytest.mark.parametrize("failure", ["absent", "rate_limited", "policy", "transient",
                                         "capacity"])
    def test_a_failed_request_keeps_its_cause(self, feed, failure):
        feed((None, "failed", failure, 55))
        result = ats.fetch_trakstar(SLUG)
        assert result.outcome == "failed" and result.failure_kind == failure
        assert result.retry_after_at == 55


class TestArchive:
    def test_every_item_is_archived_before_any_filter(self, feed, archive_spool):
        feed(_feed(_item(code="fk1", title="Pune role", city="Pune"),
                   _item(code="fk2", title="Chicago role", city="Chicago", state="IL",
                         country="United States")))
        ats.fetch_trakstar(SLUG)
        stored = archive_spool.rows()
        assert [row["item"]["title"] for row in stored] == ["Pune role", "Chicago role"]
        assert {row["board"] for row in stored} == {f"tk:{SLUG}"}
        assert {row["source"] for row in stored} == {"trakstar.com"}
        assert stored[0]["item"]["job:locationCity"] == "Pune"
        assert stored[0]["item"]["pubDate"] == "Thu, 01 Oct 2026 00:00:00 +0530"


class TestTypedGet:
    """`_get_text_typed` and `_post_json_typed` share one request path."""

    class _Response:
        status = 200

        def __init__(self, body, headers=None):
            self._body, self.headers = body, headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size=-1):
            return self._body

    def test_a_get_passes_the_gate_and_returns_text(self, monkeypatch):
        from src.dispatch.request_gate import request_scope
        sent = []

        def urlopen(request, **_kwargs):
            sent.append((request.get_method(), request.full_url))
            return self._Response(b"<rss/>")

        monkeypatch.setattr(ats.urllib.request, "urlopen", urlopen)
        admitted = []
        with request_scope(lambda: admitted.append(1), first_already_admitted=True):
            first = ats._get_text_typed("https://x/feed")
            ats._get_text_typed("https://x/feed2")
        assert first == ("<rss/>", "changed", None, None)
        assert admitted == [1] and sent[0] == ("GET", "https://x/feed")

    def test_a_body_over_the_unit_budget_is_capacity_not_schema(self, monkeypatch):
        from src.dispatch.request_gate import request_scope
        monkeypatch.setattr(ats.urllib.request, "urlopen",
                            lambda request, **_kw: self._Response(b"x" * 5000))
        with request_scope(lambda: None, first_already_admitted=True, decoded_limit=1000):
            assert ats._get_text_typed("https://x/feed") == (None, "failed", "capacity", None)

    def test_a_body_over_the_response_limit_is_capacity(self, monkeypatch):
        monkeypatch.setattr(ats.urllib.request, "urlopen", lambda request, **_kw: self._Response(
            b"", {"Content-Length": str(ats._MAX_BUFFERED_BYTES + 1)}))
        assert ats._get_text_typed("https://x/feed") == (None, "failed", "capacity", None)

    @pytest.mark.parametrize("code,failure", [(429, "rate_limited"), (404, "absent"),
                                               (410, "absent"), (403, "policy"),
                                               (500, "transient")])
    def test_a_status_becomes_a_typed_failure(self, monkeypatch, code, failure):
        import urllib.error

        def urlopen(request, **_kwargs):
            raise urllib.error.HTTPError(request.full_url, code, "x", {"Retry-After": "30"}, None)

        monkeypatch.setattr(ats.urllib.request, "urlopen", urlopen)
        text, outcome, kind, _retry = ats._get_text_typed("https://x/feed")
        assert (text, outcome, kind) == (None, "failed", failure)


def test_trakstar_is_registered_in_every_platform_table():
    from src.pipeline.freshness import POLICIES
    from src.pipeline.quality import is_ats_source
    from src.reporting.source_coverage import adapter_family
    from src.sources.description_capabilities import INLINE, description_capability

    assert ats.FETCHERS["tk"] is ats.fetch_trakstar
    assert ats.ATS_NAME["tk"] == "trakstar" and ats.ATS_SOURCE["tk"] == "trakstar.com"
    assert "tk" not in ats.OFFSET_PAGED                   # one request reads the board
    assert POLICIES["trakstar.com"].precision == "day"
    assert description_capability("trakstar") == INLINE
    assert is_ats_source("trakstar.com") is True
    assert adapter_family("trakstar.com") == "ats"
