"""Oracle Recruiting Cloud (`oc`) in src.sources.ats: the listing fetcher and the detail step.

Every payload shape here was copied from a live response (2026-10-02; Oracle, JPMorgan Chase and
EXL). The cases pinned are the ones that are SILENT in production, because none of them raises:

  1. The finder. `finder=findReqs;a=b,c=d` is ONE query parameter whose `;` `,` `=` must stay
     literal, and `location=India` is the scope. A wrong scope does not fail, it changes rows.
  2. Truncation. One board had 2,234 India rows; a fixed page budget stores the newest 600.
  3. Empty versus broken. A board with no openings still sends `requisitionList: []`. A
     response without that key is a broken read, not an empty board.
  4. Missing truth. The listing has a date but no time and no description.

No network is touched.
"""
from datetime import datetime, timezone
from urllib.parse import urlparse

import pytest

from src.sources import ats

HOST = "jpmc.fa.oraclecloud.com"


def _row(rid, title="Software Engineer", location="Bengaluru, Karnataka, India", country="IN",
         posted="2026-10-02", secondary=(), **extra):
    return {"Id": str(rid), "Title": title, "PrimaryLocation": location,
            "PrimaryLocationCountry": country, "PostedDate": posted,
            "ShortDescriptionStr": extra.pop("teaser", "Build payment systems."),
            "ExternalQualificationsStr": None, "ExternalResponsibilitiesStr": None,
            "JobType": None, "WorkplaceTypeCode": extra.pop("workplace", None),
            "secondaryLocations": [{"Name": name, "CountryCode": code}
                                   for name, code in secondary], **extra}


def _payload(rows, total):
    return {"items": [{"TotalJobsCount": total, "requisitionList": rows}]}


def _offset(url):
    return int(url.rsplit(",offset=", 1)[1])


@pytest.fixture
def listing(monkeypatch):
    """Serve the listing from a function of the offset, and record every URL requested."""
    calls = []

    def make(handler):
        def _get_text_with_etag(url, timeout=20, etag=None):
            calls.append(url)
            answer = handler(_offset(url))
            if isinstance(answer, tuple):
                return answer
            return answer, None, "changed", None, None
        monkeypatch.setattr(ats, "_get_text_with_etag", _get_text_with_etag)
        return calls

    return make


def _board(total):
    """A board of `total` rows, served 200 at a time like the real API."""
    def handler(offset):
        size = max(0, min(200, total - offset))
        return _payload([_row(offset + i) for i in range(size)], total if size else 0)
    return handler


# --------------------------------------------------------------------------- the request
class TestRequest:
    def test_finder_is_literal_scoped_to_india_and_names_no_site(self, listing):
        calls = listing(_board(1))
        ats.fetch_oracle(HOST)
        url = calls[0]
        assert urlparse(url).netloc == HOST
        assert url.endswith(
            "&finder=findReqs;limit=200,sortBy=POSTING_DATES_DESC,location=India,offset=0")
        assert "expand=requisitionList.secondaryLocations" in url
        # The listing ignores the site number, and a percent-encoded finder is rejected.
        assert "siteNumber" not in url and "%3B" not in url and "%2C" not in url

    def test_an_empty_scope_fetches_the_whole_board(self, listing, monkeypatch):
        monkeypatch.setattr("src.config.Config.ATS_OC_LOCATION", "", raising=False)
        calls = listing(_board(1))
        ats.fetch_oracle(HOST)
        assert "location=" not in calls[0]

    def test_the_scope_never_becomes_the_full_text_keyword(self, listing):
        calls = listing(_board(1))
        ats.fetch_oracle(HOST)
        assert "keyword" not in calls[0] and "selectedLocationsFacet" not in calls[0]


# --------------------------------------------------------------------------- one row
class TestRow:
    def test_a_row_keeps_every_fact_the_listing_states(self, listing):
        listing(lambda offset: _payload([_row(
            "210718313", workplace="ORA_HYBRID",
            secondary=[("Mumbai, Maharashtra, India", "IN")])], 1))
        company, jobs, etag = ats.fetch_oracle(HOST)
        job = jobs[0]
        assert company == "" and etag is None        # the catalog owns the company name
        assert job["id"] == "210718313" and job["title"] == "Software Engineer"
        assert job["location"] == "Bengaluru, Karnataka, India"
        assert job["structured_places"] == [
            {"name": "Bengaluru, Karnataka, India", "country_code": "IN"},
            {"name": "Mumbai, Maharashtra, India", "country_code": "IN"}]
        assert job["work_mode"] == "hybrid"
        assert job["_detail_spec"] == {"provider": "oracle", "slug": HOST, "id": "210718313"}

    def test_the_date_is_a_calendar_date_and_is_labelled_as_one(self, listing):
        listing(lambda offset: _payload([_row("1", posted="2026-10-02")], 1))
        job = ats.fetch_oracle(HOST).jobs[0]
        assert job["published"] == datetime(2026, 10, 2, tzinfo=timezone.utc)
        assert job["source_posted_value"] == "2026-10-02"
        assert job["publication_precision"] == "day"
        assert job["publication_provenance"] == "oracle.PostedDate"

    def test_a_missing_date_stays_missing(self, listing):
        listing(lambda offset: _payload([_row("1", posted=None)], 1))
        assert ats.fetch_oracle(HOST).jobs[0]["published"] is None

    def test_the_job_url_names_no_site(self, listing):
        """Oracle redirects this form to the tenant's ACTIVE career site."""
        listing(lambda offset: _payload([_row("336717")], 1))
        assert ats.fetch_oracle(HOST).jobs[0]["url"] == (
            f"https://{HOST}/hcmUI/CandidateExperience/en/job/336717")

    def test_a_row_without_an_id_gets_no_url(self, listing):
        row = _row("x")
        row["Id"] = None
        listing(lambda offset: _payload([row], 1))
        assert ats.fetch_oracle(HOST).jobs[0]["url"] == ""

    def test_an_unknown_workplace_code_is_not_guessed(self, listing):
        listing(lambda offset: _payload([_row("1", workplace="ORA_SOMETHING_NEW")], 1))
        assert ats.fetch_oracle(HOST).jobs[0]["work_mode"] is None

    def test_a_foreign_primary_with_an_india_secondary_keeps_both_countries(self, listing):
        listing(lambda offset: _payload([_row(
            "1", location="Seattle, WA, United States", country="US",
            secondary=[("Bengaluru, Karnataka, India", "IN")])], 1))
        places = ats.fetch_oracle(HOST).jobs[0]["structured_places"]
        assert [p["country_code"] for p in places] == ["US", "IN"]


# --------------------------------------------------------------------------- paging
class TestPaging:
    def test_a_board_of_2234_rows_is_walked_to_the_end(self, listing):
        calls = listing(_board(2234))
        result = ats.fetch_oracle(HOST)
        assert len(result.jobs) == 2234 and result.outcome == "changed"
        assert [_offset(url) for url in calls] == list(range(0, 2400, 200))
        assert result.metadata["page_count"] == 12 and result.metadata["terminal"] is True
        assert result.metadata["next_offset"] is None
        assert len({job["id"] for job in result.jobs}) == 2234

    def test_one_page_returns_a_continuation_not_a_capacity_partial(self, listing):
        listing(_board(2234))
        result = ats.fetch_oracle(HOST, start_offset=400, max_pages_override=1)
        assert len(result.jobs) == 200 and result.outcome == "changed"
        assert result.metadata["next_offset"] == 600
        assert result.metadata["reported_total"] == 2234
        assert result.metadata["terminal"] is False

    def test_the_last_page_ends_the_walk(self, listing):
        listing(_board(2234))
        result = ats.fetch_oracle(HOST, start_offset=2200, max_pages_override=1)
        assert len(result.jobs) == 34 and result.metadata["terminal"] is True
        assert result.metadata["next_offset"] is None

    def test_a_short_page_ends_the_walk_even_when_the_count_is_one_higher(self, listing):
        """Measured on Oracle's own board: TotalJobsCount 18, 17 rows."""
        calls = listing(lambda offset: _payload([_row(i) for i in range(17)], 18))
        result = ats.fetch_oracle(HOST)
        assert len(calls) == 1 and len(result.jobs) == 17
        assert result.outcome == "changed" and result.metadata["terminal"] is True

    def test_a_page_past_the_end_reports_zero_and_keeps_the_known_total(self, listing):
        listing(lambda offset: _payload([], 0))
        result = ats.fetch_oracle(HOST, start_offset=2400, max_pages_override=1,
                                  known_total=2234)
        assert result.jobs == [] and result.outcome == "changed"
        assert result.metadata["terminal"] is True
        assert result.metadata["reported_total"] == 2234

    def test_a_replayed_page_stops_the_walk_instead_of_spinning(self, listing):
        """An API that ignores `offset` would return page one for ever."""
        calls = listing(lambda offset: _payload([_row(i) for i in range(200)], 5000))
        result = ats.fetch_oracle(HOST)
        assert len(calls) == 2 and len(result.jobs) == 200
        assert result.outcome == "partial" and result.failure_kind == "schema"

    def test_the_page_cap_is_a_visible_partial_never_a_silent_cut(self, listing, monkeypatch):
        monkeypatch.setattr("src.config.Config.ATS_MAX_PAGES_PER_BOARD", 2, raising=False)
        listing(_board(1000))
        result = ats.fetch_oracle(HOST)
        assert len(result.jobs) == 400
        assert result.outcome == "partial" and result.failure_kind == "capacity"

    def test_a_later_page_failure_keeps_the_rows_already_read(self, listing):
        def handler(offset):
            if offset == 200:
                return None, None, "failed", "rate_limited", 99
            return _board(600)(offset)
        listing(handler)
        result = ats.fetch_oracle(HOST)
        assert len(result.jobs) == 200
        assert result.outcome == "partial" and result.failure_kind == "rate_limited"
        assert result.metadata["next_offset"] == 200


# --------------------------------------------------------------------------- health verdict
class TestHealthVerdict:
    def test_a_board_with_no_openings_is_an_empty_success(self, listing):
        listing(lambda offset: _payload([], 0))
        result = ats.fetch_oracle(HOST)
        assert result.outcome == "changed" and result.jobs == []
        assert result.metadata["terminal"] is True

    @pytest.mark.parametrize("body", [
        {"items": [{"TotalJobsCount": 5}]},          # `expand` was not honoured
        {"items": []},
        {"items": ["not a dict"]},
        {},
        ["a list"],
    ])
    def test_a_response_without_the_row_list_is_a_broken_read(self, listing, body):
        listing(lambda offset: body)
        result = ats.fetch_oracle(HOST)
        assert result.outcome == "failed" and result.failure_kind == "schema"
        assert result.jobs == []

    @pytest.mark.parametrize("failure", ["rate_limited", "policy", "absent", "transient"])
    def test_the_first_page_failure_keeps_its_cause(self, listing, failure):
        listing(lambda offset: (None, None, "failed", failure, 123))
        result = ats.fetch_oracle(HOST)
        assert result.outcome == "failed" and result.failure_kind == failure
        assert result.retry_after_at == 123


# --------------------------------------------------------------------------- the detail step
DETAIL = {
    "Id": "210718313", "Title": "Software Engineer",
    "PrimaryLocation": "Mumbai, Maharashtra, India", "PrimaryLocationCountry": "IN",
    "ExternalDescriptionStr": "<p>You will build payment APIs. 5+ years of experience.</p>",
    "ExternalResponsibilitiesStr": "<ul><li>Own the settlement service.</li></ul>",
    "ExternalQualificationsStr": "<p>Java and Kafka.</p>",
    "ShortDescriptionStr": "Drive business impact.",
    "CorporateDescriptionStr": "<p>ABOUT US: we are a bank with 200 years of history.</p>",
    "OrganizationDescriptionStr": "<p>ABOUT THE TEAM: the CIB division.</p>",
    "ExternalPostedStartDate": "2026-10-02T17:40:21+00:00",
    "JobSchedule": "Full time", "WorkplaceTypeCode": "ORA_ON_SITE",
    "secondaryLocations": [{"Name": "Pune, Maharashtra, India", "CountryCode": "IN"}],
}
SPEC = {"provider": "oracle", "slug": HOST, "id": "210718313"}


@pytest.fixture
def detail(monkeypatch):
    calls = []

    def make(payload):
        def _get_json(url, timeout=20, retries=0, etag=None):
            calls.append(url)
            return payload
        monkeypatch.setattr(ats, "_get_json", _get_json)
        return calls

    return make


class TestDetail:
    def test_it_reads_the_detail_resource_by_quoted_id_with_no_site(self, detail):
        calls = detail({"items": [DETAIL]})
        ats.fetch_ats_detail(SPEC)
        assert calls == [f"https://{HOST}/hcmRestApi/resources/latest/"
                         "recruitingCEJobRequisitionDetails?onlyData=true&expand=all"
                         "&finder=ById;Id=%22210718313%22"]

    def test_the_duties_text_is_this_job_and_not_the_company_boilerplate(self, detail):
        detail({"items": [DETAIL]})
        update, status = ats.fetch_ats_detail(SPEC)
        text = update["role_evidence_raw"]
        assert status == "complete"
        for part in ("build payment APIs", "settlement service", "Java and Kafka",
                     "Drive business impact"):
            assert part in text
        assert "ABOUT US" not in text and "ABOUT THE TEAM" not in text
        assert update["role_evidence_source"] == "oracle_description"

    def test_experience_comes_from_the_job_text(self, detail):
        detail({"items": [DETAIL]})
        update, _status = ats.fetch_ats_detail(SPEC)
        assert update["experience"] and update["experience_source"] == "jd_numeric"

    def test_boilerplate_years_are_not_read_as_a_requirement(self, detail):
        row = dict(DETAIL, ExternalDescriptionStr="<p>You will build payment APIs.</p>")
        detail({"items": [row]})
        update, _status = ats.fetch_ats_detail(SPEC)
        assert update["experience"] is None and update["experience_source"] is None

    def test_detail_facts_replace_list_facts_only_when_present(self, detail):
        detail({"items": [DETAIL]})
        update, _status = ats.fetch_ats_detail(SPEC)
        assert update["job_type"] == "Full time" and update["work_mode"] == "onsite"
        assert [p["name"] for p in update["structured_places"]] == [
            "Mumbai, Maharashtra, India", "Pune, Maharashtra, India"]

        bare = {"Id": "1", "Title": "Engineer", "ExternalDescriptionStr": "Build things."}
        detail({"items": [bare]})
        update, _status = ats.fetch_ats_detail(SPEC)
        assert not {"job_type", "work_mode", "structured_places"} & set(update)

    def test_a_removed_requisition_is_permanent(self, detail):
        """Measured: Oracle answers 200 with an empty `items` for an id that is gone."""
        detail({"items": []})
        assert ats.fetch_ats_detail(SPEC) == (None, "permanent")

    @pytest.mark.parametrize("body", [None, {}, {"items": None}, ["a list"]])
    def test_an_unreadable_answer_is_retried(self, detail, body):
        detail(body)
        assert ats.fetch_ats_detail(SPEC) == (None, "retry")

    def test_an_id_is_escaped_in_the_url(self, detail):
        calls = detail({"items": []})
        ats.fetch_ats_detail(dict(SPEC, id='REQ 12"3'))
        assert calls[0].endswith("&finder=ById;Id=%22REQ%2012%223%22")


# --------------------------------------------------------------------------- the archive
class TestArchive:
    def test_every_list_row_is_archived_before_any_filter(self, listing, archive_spool):
        rows = [_row("1"), _row("2", location="Seattle, WA, United States", country="US")]
        listing(lambda offset: _payload(rows, 2))
        ats.fetch_oracle(HOST)
        stored = archive_spool.rows()
        assert [row["item"] for row in stored] == rows
        assert {row["source"] for row in stored} == {"oraclecloud.com"}
        assert {row["board"] for row in stored} == {f"oc:{HOST}"}
        assert {row["kind"] for row in stored} == {"list"}

    def test_the_detail_is_archived_as_a_second_fuller_record(self, detail, archive_spool):
        detail({"items": [DETAIL]})
        ats.fetch_ats_detail(SPEC)
        stored = archive_spool.rows()
        assert len(stored) == 1 and stored[0]["kind"] == "detail"
        assert stored[0]["item"] == DETAIL and stored[0]["board"] == f"oc:{HOST}"


# --------------------------------------------------------------------------- the registries
def test_oracle_is_registered_in_every_platform_table():
    from src.pipeline.freshness import POLICIES
    from src.pipeline.quality import is_ats_source
    from src.reporting.source_coverage import adapter_family
    from src.sources.description_capabilities import SELECTIVE_DETAIL, description_capability

    assert ats.FETCHERS["oc"] is ats.fetch_oracle
    assert ats.ATS_NAME["oc"] == "oracle" and ats.ATS_SOURCE["oc"] == "oraclecloud.com"
    assert "oc" in ats.OFFSET_PAGED
    assert POLICIES["oraclecloud.com"].precision == "day"
    assert description_capability("oracle") == SELECTIVE_DETAIL
    assert is_ats_source("oraclecloud.com") is True
    assert adapter_family("oraclecloud.com") == "ats"
