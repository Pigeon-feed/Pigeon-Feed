"""iCIMS (`ic`) in src.sources.ats: the listing fetcher, the detail step and the HTTP helper.

The card markup below is copied from live pages (2026-10-03; Quest, MSCI, Teleperformance).
The three tenants show the same fields in three different places, which is the whole problem:
a reader keyed on one layout returns an empty location on the next tenant, and an empty
location drops every row of that board without an error.

No network is touched.
"""
import json
from datetime import datetime, timezone

import pytest

from src.sources import ats

SLUG = "careers-quest"


def _tag(label, value, *, sr_label=False):
    """A field in the `additionalFields` shape (a definition list)."""
    inner = (f'<span class="glyphicons glyphicons-map-marker" aria-hidden="true"></span>\n'
             f'<span class="sr-only field-label">{label}</span>\n' if sr_label else label)
    return (f'<div class="iCIMS_JobHeaderTag">\n<dt class="iCIMS_JobHeaderField">{inner}</dt>\n'
            f'<dd class="iCIMS_JobHeaderData"><span >\n{value}</span>\n</dd>\n</div>\n')


def _header(label, value, *, title=None, side="left"):
    """A field in the header shape (a column above the title)."""
    attr = f' title="{title}"' if title else " "
    hidden = f'<span class="sr-only">({title})</span>' if title else ""
    return (f'<div class="col-xs-6 header {side}">\n'
            f'<span class="sr-only field-label">{label}</span>\n'
            f'<span{attr}>\n{value}{hidden}</span>\n</div>\n')


def _card(job_id, title, *, header="", tags="", host="careers-quest", teaser="",
          title_label="Title"):
    return (f'<li class="iCIMS_JobCardItem">\n<div class="row">\n{header}'
            f'<div class="col-xs-12 title">\n'
            f'<a href="https://{host}.icims.com/jobs/{job_id}/some-title/job?in_iframe=1" '
            f'class="iCIMS_Anchor" title="{job_id} - {title}">\n'
            f'<span class="sr-only field-label">{title_label}</span>\n<h3 >\n{title}</h3>\n</a>\n'
            f'</div>\n<div class="col-xs-12 description">{teaser}</div>\n'
            f'<div class="col-xs-12 additionalFields">\n<dl class="iCIMS_JobHeaderGroup">\n'
            f'{tags}</dl>\n</div>\n</div>\n</li>\n')


def _page(cards, *, page=1, pages=1, company="Quest", pager=True):
    pager = (f'<div class="iCIMS_Paging text-center"><span class="sr-only">Page</span>\n{page}\n'
             f'<span class="sr-only">\nof {pages}</span></div>' if cards and pager else "")
    return (f"<html><head><title>Job Listings at {company}</title></head><body>"
            f'<div class="iCIMS_MainWrapper"><ul class="iCIMS_JobsTable">\n{"".join(cards)}</ul>\n'
            f"{pager}</div></body></html>")


def _quest_card(job_id, title="QA Engineer", location="APJ-IN-TG-Hyderabad", **kw):
    """Layout 1: the location is a tag behind a map-marker, labelled "Location". No date."""
    return _card(job_id, title, tags=_tag("Job ID", f"2026-{job_id}")
                 + _tag("Location", location, sr_label=True)
                 + _tag("Position Type", "Regular Full-Time"), **kw)


def _msci_card(job_id, label="4 hours ago", stamp="10/2/2026 11:58 AM",
               location="US-NY-New York"):
    """Layout 2: a date in the header, the location as a tag labelled "Job Locations"."""
    return _card(job_id, "Risk Engineer", host="uscareers-msci",
                 header=_header("", "") + _header("Job Post Information* : Posted Date", label,
                                                  title=stamp, side="right"),
                 tags=_tag("ID", f"2026-{job_id}") + _tag("Job Locations", location, sr_label=True))


def _tp_card(job_id, location="MY-Kuala Lumpur-Kuala Lumpur", label="1 year ago",
             stamp="7/28/2025 5:49 AM"):
    """Layout 3: the location in the header, and the tag behind the marker is the COUNTRY."""
    return _card(job_id, "Operations Supervisor", host="careers-teleperformance",
                 title_label="Job Posting Title",
                 header=_header("Job Locations", location)
                 + _header("Requisition Post Information* : Posted Date", label, title=stamp,
                           side="right"),
                 tags=_tag("Requisition ID", f"2025-{job_id}")
                 + _tag("Country", "Malaysia", sr_label=True))


@pytest.fixture
def site(monkeypatch):
    """Serve the listing from a function of the page number, and record every URL."""
    calls = []

    def make(handler):
        def _get_text_as_browser(url, *, profile, timeout=25):
            calls.append((url, profile))
            page = int(url.rsplit("&pr=", 1)[1])
            answer = handler(page)
            if isinstance(answer, tuple):
                return answer
            return answer, "changed", None, None
        monkeypatch.setattr(ats, "_get_text_as_browser", _get_text_as_browser)
        return calls

    return make


# --------------------------------------------------------------------------- the request
class TestRequest:
    def test_it_asks_as_a_browser_and_scopes_by_country(self, site):
        calls = site(lambda page: _page([_quest_card(1)]))
        ats.fetch_icims(SLUG)
        url, profile = calls[0]
        assert url == ("https://careers-quest.icims.com/jobs/search?ss=1&in_iframe=1"
                       "&searchLocation=India&pr=0")
        assert profile == "chrome124"
        assert "searchKeyword" not in url          # the keyword returns Indianapolis rows

    def test_an_empty_scope_reads_the_whole_board(self, site, monkeypatch):
        monkeypatch.setattr("src.config.Config.ATS_IC_LOCATION", "", raising=False)
        calls = site(lambda page: _page([_quest_card(1)]))
        ats.fetch_icims(SLUG)
        assert "searchLocation" not in calls[0][0]


# --------------------------------------------------------------------------- one card
class TestCard:
    def test_the_location_is_found_in_every_layout(self, site):
        """The bug this replaces: a layout-keyed reader found one of these and returned ""
        for the others."""
        site(lambda page: _page([_quest_card(1, location="APJ-IN-TG-Hyderabad"),
                                 _msci_card(2, location="US-NY-New York"),
                                 _tp_card(3, location="MY-Kuala Lumpur-Kuala Lumpur")]))
        jobs = ats.fetch_icims(SLUG).jobs
        assert [job["location"] for job in jobs] == [
            "APJ-IN-TG-Hyderabad", "US-NY-New York", "MY-Kuala Lumpur-Kuala Lumpur"]

    def test_a_teaser_with_its_own_list_does_not_cut_the_card(self, site):
        teaser = "<p>You will:</p><ul><li>build</li><li>ship</li></ul>"
        site(lambda page: _page([_quest_card(1, teaser=teaser, location="IN-Remote"),
                                 _quest_card(2, location="US-TX-Austin")]))
        jobs = ats.fetch_icims(SLUG).jobs
        assert [job["location"] for job in jobs] == ["IN-Remote", "US-TX-Austin"]

    def test_a_row_keeps_the_facts_of_the_card(self, site):
        site(lambda page: _page([_quest_card(13742)]))
        company, jobs, etag = ats.fetch_icims(SLUG)
        job = jobs[0]
        assert company == "Quest" and etag is None
        assert job["id"] == "13742" and job["title"] == "QA Engineer"
        assert job["url"] == "https://careers-quest.icims.com/jobs/13742/some-title/job"
        assert job["job_type"] == "Regular Full-Time"
        assert job["published"] is None                 # the job page states the date
        assert job["publication_precision"] == "day"
        assert job["_detail_spec"] == {
            "provider": "icims", "slug": SLUG, "id": "13742",
            "url": "https://careers-quest.icims.com/jobs/13742/some-title/job?in_iframe=1",
            "date_from_detail": True, "stale_hint": False}

    def test_an_alias_host_in_the_card_url_is_kept(self, site):
        """`careers-msci` answers with cards that link to `uscareers-msci`."""
        site(lambda page: _page([_msci_card(5952)]))
        job = ats.fetch_icims("careers-msci").jobs[0]
        assert job["url"].startswith("https://uscareers-msci.icims.com/jobs/5952/")

    def test_the_company_is_the_name_the_site_states(self, site):
        site(lambda page: _page([_msci_card(1)], company="MSCI Inc."))
        assert ats.fetch_icims("careers-msci").company == "MSCI Inc."

    def test_without_a_stated_name_the_slug_gives_one(self, site):
        site(lambda page: _page([_quest_card(1)]).replace("Job Listings at Quest", "Careers"))
        assert ats.fetch_icims("uscareers-acme-labs").company == "Acme Labs"

    @pytest.mark.parametrize("label,stale", [
        ("4 hours ago", False), ("1 day ago", False), ("2 days ago", False),
        ("3 days ago", True), ("12 days ago", True), ("1 week ago", True),
        ("2 months ago", True), ("1 year ago", True),
        ("hace 3 semanas", False),            # not English: no hint, so the detail is bought
    ])
    def test_a_clearly_old_label_becomes_a_stale_hint(self, site, label, stale):
        site(lambda page: _page([_msci_card(1, label=label)]))
        job = ats.fetch_icims(SLUG).jobs[0]
        assert job["_detail_spec"]["stale_hint"] is stale
        assert job["published"] is None
        assert job["source_posted_value"] == "10/2/2026 11:58 AM"


class TestPlaces:
    @pytest.mark.parametrize("raw,expected", [
        ("APJ-IN-TG-Hyderabad", [{"name": "Hyderabad", "country_code": "IN"}]),
        ("IN-Remote", [{"name": "Remote", "country_code": "IN"}]),
        ("APJ-IN-Remote", [{"name": "Remote", "country_code": "IN"}]),
        # Indiana, not India: the country is the FIRST code.
        ("US-IN-Indianapolis", [{"name": "Indianapolis", "country_code": "US"}]),
        ("AMER-US-IN-Indianapolis", [{"name": "Indianapolis", "country_code": "US"}]),
        ("US-NC-Winston-Salem", [{"name": "Winston-Salem", "country_code": "US"}]),
        ("MY-Kuala Lumpur-Kuala Lumpur", [{"name": "Kuala Lumpur", "country_code": "MY"}]),
        ("US-NY-New York | GB-LND-London | IN-KA-Bengaluru", [
            {"name": "New York", "country_code": "US"}, {"name": "London", "country_code": "GB"},
            {"name": "Bengaluru", "country_code": "IN"}]),
        ("Hyderabad, India", [{"name": "Hyderabad, India"}]),     # not the code format
        ("", []),
    ])
    def test_the_country_is_read_by_position(self, raw, expected):
        assert ats._icims_places(raw) == expected

    def test_the_gate_reads_indiana_as_foreign_and_india_as_india(self):
        from src.pipeline.location_contract import parse_location

        def verdict(raw):
            return parse_location(raw, structured_places=ats._icims_places(raw),
                                  location_source="listing").india_eligibility

        assert verdict("US-IN-Indianapolis") == "ineligible"
        assert verdict("APJ-IN-Remote") == "eligible"
        assert verdict("APJ-IN-TG-Hyderabad") == "eligible"
        assert verdict("US-NY-New York | IN-KA-Bengaluru") == "eligible"
        assert verdict("MY-Kuala Lumpur-Kuala Lumpur") == "ineligible"


# --------------------------------------------------------------------------- paging
class TestPaging:
    def test_the_pager_ends_the_walk(self, site):
        calls = site(lambda page: _page([_quest_card(page * 100 + i) for i in range(20)],
                                        page=page + 1, pages=3))
        result = ats.fetch_icims(SLUG)
        assert len(calls) == 3 and len(result.jobs) == 60
        assert result.outcome == "changed" and result.metadata["terminal"] is True
        assert result.metadata["next_offset"] is None

    def test_one_page_returns_a_continuation(self, site):
        site(lambda page: _page([_quest_card(page * 100 + i) for i in range(50)],
                                page=page + 1, pages=7))
        result = ats.fetch_icims(SLUG, start_offset=2, max_pages_override=1)
        assert len(result.jobs) == 50 and result.outcome == "changed"
        assert result.metadata["next_offset"] == 3 and result.metadata["terminal"] is False

    def test_the_last_page_is_terminal(self, site):
        site(lambda page: _page([_quest_card(i) for i in range(6)], page=page + 1, pages=7))
        result = ats.fetch_icims(SLUG, start_offset=6, max_pages_override=1)
        assert result.metadata["terminal"] is True and result.metadata["next_offset"] is None

    def test_cards_without_a_pager_cost_one_more_request_and_no_row(self, site):
        def handler(page):
            if page == 0:
                return _page([_quest_card(1)], pager=False)
            return _page([])
        calls = site(handler)
        result = ats.fetch_icims(SLUG)
        assert len(calls) == 2 and len(result.jobs) == 1 and result.outcome == "changed"

    def test_a_replayed_page_stops_the_walk(self, site):
        calls = site(lambda page: _page([_quest_card(i) for i in range(20)], page=1, pages=9))
        result = ats.fetch_icims(SLUG)
        assert len(calls) == 2 and len(result.jobs) == 20
        assert result.outcome == "partial" and result.failure_kind == "schema"

    def test_the_page_cap_is_a_visible_partial(self, site, monkeypatch):
        monkeypatch.setattr("src.config.Config.ATS_MAX_PAGES_PER_BOARD", 2, raising=False)
        site(lambda page: _page([_quest_card(page * 100 + i) for i in range(20)],
                                page=page + 1, pages=9))
        result = ats.fetch_icims(SLUG)
        assert len(result.jobs) == 40
        assert result.outcome == "partial" and result.failure_kind == "capacity"


# --------------------------------------------------------------------------- health verdict
class TestHealthVerdict:
    def test_a_board_with_no_india_rows_is_an_empty_success(self, site):
        site(lambda page: _page([]))
        result = ats.fetch_icims(SLUG)
        assert result.outcome == "changed" and result.jobs == []
        assert result.metadata["terminal"] is True

    def test_a_page_that_is_not_a_listing_is_a_broken_read(self, site):
        """A parked subdomain answers 200 with a 140-byte redirect stub."""
        site(lambda page: "<html><script>location='https://example.com'</script></html>")
        result = ats.fetch_icims(SLUG)
        assert result.outcome == "failed" and result.failure_kind == "schema"

    def test_cards_with_no_readable_job_id_are_a_broken_read_not_an_empty_board(self, site):
        broken = _page([_quest_card(1)]).replace('class="iCIMS_Anchor"', 'class="new-anchor"')
        site(lambda page: broken)
        result = ats.fetch_icims(SLUG)
        assert result.outcome == "failed" and result.failure_kind == "schema"

    @pytest.mark.parametrize("failure", ["policy", "rate_limited", "absent", "transient",
                                         "configuration"])
    def test_the_first_page_failure_keeps_its_cause(self, site, failure):
        site(lambda page: (None, "failed", failure, 55))
        result = ats.fetch_icims(SLUG)
        assert result.outcome == "failed" and result.failure_kind == failure
        assert result.retry_after_at == 55

    def test_a_later_page_failure_keeps_the_rows_already_read(self, site):
        def handler(page):
            if page == 1:
                return None, "failed", "policy", None
            return _page([_quest_card(i) for i in range(20)], page=1, pages=3)
        site(handler)
        result = ats.fetch_icims(SLUG)
        assert len(result.jobs) == 20
        assert result.outcome == "partial" and result.failure_kind == "policy"
        assert result.metadata["next_offset"] == 1


# --------------------------------------------------------------------------- the detail step
POSTING = {
    "@context": "http://schema.org", "@type": "JobPosting", "title": "HR Operations Advisor",
    "datePosted": "2026-10-02T04:00:00.000Z", "validThrough": "2027-10-02T04:00:00.000Z",
    "description": "<p>You will run payroll for 3,000 staff. 4+ years of experience.</p>",
    "employmentType": "FULL_TIME",
    "hiringOrganization": {"@type": "Organization", "name": "Quest Software"},
    "jobLocation": [{"@type": "Place", "address": {
        "@type": "PostalAddress", "addressCountry": "IN", "addressLocality": "Hyderabad",
        "addressRegion": "TG", "postalCode": "500032", "postOfficeBoxNumber": "UNAVAILABLE"}}],
}
SPEC = {"provider": "icims", "slug": SLUG, "id": "13000",
        "url": "https://careers-quest.icims.com/jobs/13000/hr/job?in_iframe=1"}


def _job_page(posting):
    return ('<html><head><script type="application/ld+json">' + json.dumps(posting)
            + "</script></head><body>job</body></html>")


@pytest.fixture
def job_page(monkeypatch):
    calls = []

    def make(answer):
        def _get_text_as_browser(url, *, profile, timeout=25):
            calls.append((url, profile))
            if isinstance(answer, tuple):
                return answer
            return answer, "changed", None, None
        monkeypatch.setattr(ats, "_get_text_as_browser", _get_text_as_browser)
        return calls

    return make


class TestDetail:
    def test_it_reads_the_page_that_has_the_json_ld_block(self, job_page):
        calls = job_page(_job_page(POSTING))
        ats.fetch_ats_detail(SPEC)
        assert calls == [(SPEC["url"], "chrome124")]

    def test_the_date_and_the_duties_come_from_the_job_page(self, job_page):
        job_page(_job_page(POSTING))
        update, status = ats.fetch_ats_detail(SPEC)
        assert status == "complete"
        assert update["published"].isoformat() == "2026-10-02T04:00:00+00:00"
        assert update["source_posted_value"] == "2026-10-02T04:00:00.000Z"
        assert "run payroll" in update["role_evidence_raw"]
        assert update["role_evidence_source"] == "icims_description"
        assert update["experience"] and update["experience_source"] == "jd_numeric"
        assert update["structured_places"] == [
            {"name": "Hyderabad", "region": "TG", "country_code": "IN"}]

    def test_placeholders_are_not_places(self, job_page):
        """Measured: a remote India job reads Remote / UNAVAILABLE / IN."""
        posting = dict(POSTING, jobLocation=[{"address": {
            "addressCountry": "IN", "addressLocality": "Remote",
            "addressRegion": "UNAVAILABLE"}}])
        job_page(_job_page(posting))
        update, _status = ats.fetch_ats_detail(SPEC)
        assert update["structured_places"] == [
            {"name": "Remote", "region": "", "country_code": "IN"}]
        assert update["work_mode"] == "remote"

    def test_a_telecommute_posting_is_remote(self, job_page):
        job_page(_job_page(dict(POSTING, jobLocationType="TELECOMMUTE")))
        assert ats.fetch_ats_detail(SPEC)[0]["work_mode"] == "remote"

    def test_a_missing_date_stays_missing(self, job_page):
        posting = {k: v for k, v in POSTING.items() if k != "datePosted"}
        job_page(_job_page(posting))
        update, status = ats.fetch_ats_detail(SPEC)
        assert status == "complete" and update["published"] is None

    def test_a_page_that_is_not_a_job_posting_is_permanent(self, job_page):
        job_page("<html><body>This job is no longer available.</body></html>")
        assert ats.fetch_ats_detail(SPEC) == (None, "permanent")

    def test_a_removed_page_is_permanent_and_a_block_is_retried(self, job_page):
        job_page((None, "failed", "absent", None))
        assert ats.fetch_ats_detail(SPEC) == (None, "permanent")
        job_page((None, "failed", "policy", None))
        assert ats.fetch_ats_detail(SPEC) == (None, "retry")

    def test_another_json_ld_block_before_the_posting_is_skipped(self, job_page):
        page = ('<script type="application/ld+json">{"@type": "Organization"}</script>'
                '<script type="application/ld+json">not json</script>' + _job_page(POSTING))
        job_page(page)
        assert ats.fetch_ats_detail(SPEC)[1] == "complete"


# --------------------------------------------------------------------------- the archive
class TestArchive:
    def test_every_card_is_archived_before_any_filter(self, site, archive_spool):
        site(lambda page: _page([_quest_card(1, location="IN-Remote"),
                                 _quest_card(2, location="US-TX-Austin")]))
        ats.fetch_icims(SLUG)
        stored = archive_spool.rows()
        assert [row["item"]["id"] for row in stored] == ["1", "2"]
        assert all("iCIMS_JobHeaderData" in row["item"]["html"] for row in stored)
        assert {row["source"] for row in stored} == {"icims.com"}
        assert {row["board"] for row in stored} == {f"ic:{SLUG}"}

    def test_the_job_page_posting_is_archived_as_a_detail(self, job_page, archive_spool):
        job_page(_job_page(POSTING))
        ats.fetch_ats_detail(SPEC)
        stored = archive_spool.rows()
        assert len(stored) == 1 and stored[0]["kind"] == "detail"
        assert stored[0]["item"] == POSTING


# --------------------------------------------------------------------------- the HTTP helper
class _Response:
    def __init__(self, status, body=b"", headers=None):
        self.status_code, self.content, self.headers = status, body, headers or {}
        self.closed = False

    def close(self):
        self.closed = True


class _Session:
    def __init__(self, response):
        self.response, self.calls = response, []

    def get(self, url, timeout=None):
        self.calls.append(url)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class TestBrowserHelper:
    def _use(self, monkeypatch, response):
        session = _Session(response)
        monkeypatch.setattr(ats, "_browser_session", lambda profile: session)
        return session

    def test_a_200_is_decoded_and_the_response_is_closed(self, monkeypatch):
        response = _Response(200, "<p>café</p>".encode("utf-8"))
        self._use(monkeypatch, response)
        assert ats._get_text_as_browser("https://x", profile="chrome124") == (
            "<p>café</p>", "changed", None, None)
        assert response.closed is True

    @pytest.mark.parametrize("status,failure", [
        (405, "policy"), (403, "policy"), (404, "absent"), (410, "absent"),
        (429, "rate_limited"), (500, "transient"), (302, "transient")])
    def test_a_status_becomes_a_typed_failure(self, monkeypatch, status, failure):
        self._use(monkeypatch, _Response(status))
        text, outcome, kind, _retry = ats._get_text_as_browser("https://x", profile="chrome124")
        assert (text, outcome, kind) == (None, "failed", failure)

    def test_retry_after_is_kept(self, monkeypatch):
        self._use(monkeypatch, _Response(429, headers={"Retry-After": "120"}))
        retry_at = ats._get_text_as_browser("https://x", profile="chrome124")[3]
        assert retry_at is not None and retry_at > 0

    def test_a_missing_client_library_is_our_failure_not_a_dead_board(self, monkeypatch):
        def boom(profile):
            raise ImportError("No module named 'curl_cffi'")
        monkeypatch.setattr(ats, "_browser_session", boom)
        assert ats._get_text_as_browser("https://x", profile="chrome124") == (
            None, "failed", "configuration", None)

    def test_a_network_error_is_transient(self, monkeypatch):
        self._use(monkeypatch, ConnectionError("reset"))
        assert ats._get_text_as_browser("https://x", profile="chrome124")[2] == "transient"

    def test_an_oversized_body_is_refused(self, monkeypatch):
        self._use(monkeypatch, _Response(200, b"x" * (8 * 1024 * 1024 + 1)))
        assert ats._get_text_as_browser("https://x", profile="chrome124")[2] == (
            "response_too_large")

    def test_every_request_passes_the_dispatcher_gate(self, monkeypatch):
        from src.dispatch.request_gate import request_scope

        self._use(monkeypatch, _Response(200, b"ok"))
        admitted = []
        with request_scope(lambda: admitted.append(1), first_already_admitted=True):
            ats._get_text_as_browser("https://x/1", profile="chrome124")
            ats._get_text_as_browser("https://x/2", profile="chrome124")
        assert admitted == [1]          # the unit paid for request one; request two is gated


def test_icims_is_registered_in_every_platform_table():
    from src.pipeline.freshness import POLICIES
    from src.pipeline.quality import is_ats_source
    from src.reporting.source_coverage import adapter_family
    from src.sources.description_capabilities import SELECTIVE_DETAIL, description_capability

    assert ats.FETCHERS["ic"] is ats.fetch_icims
    assert ats.ATS_NAME["ic"] == "icims" and ats.ATS_SOURCE["ic"] == "icims.com"
    assert "ic" in ats.OFFSET_PAGED
    assert POLICIES["icims.com"].precision == "day"
    assert description_capability("icims") == SELECTIVE_DETAIL
    assert is_ats_source("icims.com") is True
    assert adapter_family("icims.com") == "ats"


# --------------------------------------------------------------------------- measured traps
class TestLocationLabels:
    """Measured on 12 live tenants: the location label is not one label."""

    def _fields(self, card):
        return ats._icims_fields(card)

    def test_a_location_split_over_two_labels_is_joined(self):
        """careers-cellularsales: "Location : City" and "Location : State/Province"."""
        card = _card(1, "Sales Consultant", header=_header("Location : City", "Joplin")
                     + _header("Location : State/Province (Full Name)", "Missouri", side="right"))
        assert ats._icims_location(self._fields(card)) == "Joplin, Missouri"

    def test_a_card_with_no_location_label_has_no_location_text(self):
        """clinical-usap shows "Metro Area"; express-northwesternmutual shows "Address"."""
        card = _card(1, "Anesthesiologist", header=_header("Metro Area", "Amarillo, TX"))
        assert ats._icims_location(self._fields(card)) == ""

    def test_under_the_country_scope_such_a_row_is_still_an_india_row(self, site):
        from src.pipeline.location_contract import parse_location

        site(lambda page: _page([_card(1, "Engineer",
                                       header=_header("Metro Area", "Hyderabad Metro"))]))
        job = ats.fetch_icims(SLUG).jobs[0]
        assert job["location"] == "" and job["india_context"] is True
        facts = parse_location(job["location"], structured_places=job["structured_places"],
                               india_context=job["india_context"], location_source="listing")
        assert facts.india_eligibility == "eligible"

    def test_without_the_scope_nothing_is_assumed(self, site, monkeypatch):
        from src.pipeline.location_contract import parse_location

        monkeypatch.setattr("src.config.Config.ATS_IC_LOCATION", "", raising=False)
        site(lambda page: _page([_card(1, "Engineer",
                                       header=_header("Metro Area", "Amarillo, TX"))]))
        job = ats.fetch_icims(SLUG).jobs[0]
        assert job["india_context"] is False
        facts = parse_location(job["location"], structured_places=job["structured_places"],
                               india_context=job["india_context"], location_source="listing")
        assert facts.india_eligibility == "unknown"

    def test_the_site_name_is_found_behind_a_prefix(self, site):
        """Live titles: "LII Careers - Job Listings at Lennox International"."""
        page = _page([_quest_card(1)]).replace(
            "<title>Job Listings at Quest</title>",
            "<title>LII Careers - Job Listings at Lennox International</title>")
        site(lambda _page_number: page)
        assert ats.fetch_icims("uscareers-lennox").company == "Lennox International"


class TestGeneratedDate:
    """A tenant that hides its posted date gets `datePosted = request time - 2 years`."""
    NOW = datetime(2026, 10, 2, 20, 36, 51, tzinfo=timezone.utc)

    def test_a_real_date_is_kept(self):
        posting = {"datePosted": "2026-09-10T04:00:00.000Z",
                   "validThrough": "2027-09-10T04:00:00.000Z"}
        assert ats._icims_posted(posting, now=self.NOW).isoformat() == "2026-09-10T04:00:00+00:00"

    def test_request_time_minus_two_years_is_not_a_date(self):
        """Copied from a live response fetched at 20:36:51 UTC on 2026-10-02."""
        posting = {"datePosted": "2024-10-02T20:36:51.481Z",
                   "validThrough": "2027-10-02T20:36:51.481Z"}
        assert ats._icims_posted(posting, now=self.NOW) is None
        assert ats._icims_posted({"datePosted": "2024-10-02T20:36:51.481Z"}, now=self.NOW) is None

    def test_an_old_real_date_is_still_a_date(self):
        """Copied from live postings: `validThrough` is the NEXT anniversary, so it is two
        years after a posting that is more than one year old. That is not a generated pair."""
        for posted, valid in (("2025-07-15T04:00:00.000Z", "2027-07-15T04:00:00.000Z"),
                              ("2025-12-18T05:00:00.000Z", "2027-12-18T05:00:00.000Z"),
                              ("2024-03-07T05:00:00.000Z", "2025-03-07T05:00:00.000Z")):
            assert ats._icims_posted({"datePosted": posted, "validThrough": valid},
                                     now=self.NOW) is not None

    def test_a_real_date_two_years_old_to_the_day_is_kept(self):
        posting = {"datePosted": "2024-10-02T04:00:00.000Z"}
        assert ats._icims_posted(posting, now=self.NOW) is not None

    def test_a_leap_day_does_not_break_the_check(self):
        assert ats._icims_posted({"datePosted": "2024-02-29T05:00:00.000Z"},
                                 now=self.NOW) is not None

    def test_a_generated_date_never_reaches_the_job(self, job_page, monkeypatch):
        real = ats._icims_posted
        monkeypatch.setattr(ats, "_icims_posted", lambda posting: real(posting, now=self.NOW))
        posting = dict(POSTING, datePosted="2024-10-02T20:36:51.481Z",
                       validThrough="2027-10-02T20:36:51.481Z")
        job_page(_job_page(posting))
        update, status = ats.fetch_ats_detail(SPEC)
        assert status == "complete"
        assert update["published"] is None and update["source_posted_value"] is None
        assert "run payroll" in update["role_evidence_raw"]      # the rest is still real


class TestDetailLocationTruth:
    def test_the_job_page_country_replaces_the_list_context(self, job_page):
        job_page(_job_page(POSTING))
        assert ats.fetch_ats_detail(SPEC)[0]["india_context"] is False

    def test_an_indiana_job_read_as_india_from_a_two_part_code_is_corrected(self, job_page):
        """List code `IN-Fort Wayne` (Indiana on one live tenant) reads as country IN."""
        from src.pipeline.location_contract import parse_location

        listed = ats._icims_places("IN-Fort Wayne")
        assert listed == [{"name": "Fort Wayne", "country_code": "IN"}]
        posting = dict(POSTING, jobLocation=[{"address": {
            "addressCountry": "US", "addressLocality": "Fort Wayne", "addressRegion": "IN"}}])
        job_page(_job_page(posting))
        update, _status = ats.fetch_ats_detail(SPEC)
        final = parse_location("IN-Fort Wayne", structured_places=update["structured_places"],
                               india_context=update["india_context"])
        assert final.india_eligibility == "ineligible"

    def test_a_job_page_with_no_address_keeps_the_list_reading(self, job_page):
        posting = {k: v for k, v in POSTING.items() if k != "jobLocation"}
        job_page(_job_page(posting))
        update, _status = ats.fetch_ats_detail(SPEC)
        assert "structured_places" not in update and "india_context" not in update
