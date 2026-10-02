"""Oracle Taleo Enterprise (`tl`) in src.sources.ats: the listing fetcher and the detail step.

The payload shapes are copied from live zones (2026-10-03: Hyatt, Worley, University of
Colorado, AAR, Schneider). The row is a bare array of whatever columns the customer configured,
so the cases pinned here are the ones a single zone can never show:

  1. a zone with a date column, a zone without one, a zone with no location column;
  2. the India facet: present, absent, and the same answer for every page of one walk;
  3. `totalCount` is larger than the number of rows, and the last page can be empty;
  4. the `tz` header, without which the search fails and with which the date is a UTC date;
  5. an answer that holds more rows than the page size it states: the row list another
     client's `pageSize` left on the zone's servers.

No network is touched.
"""
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from src.sources import ats

SLUG = "hyatt/1"
SECTION_PAGE = ("<html><head><title>Job Search</title></head><body>"
                + "x" * 6000 + "<script>var portal = '460210089';</script></body></html>")
LOCATION_FACET = {"id": "LOCATION", "facetValueResults": [
    {"id": "111", "text": "United States", "quantity": "1418", "level": 1},
    {"id": "200001233", "text": "India", "quantity": "409", "level": 1},
    {"id": "999", "text": "Indiana", "quantity": "53", "level": 2}]}


def _hyatt_row(n, location="IN-MH-Pune", posted="Oct 2, 2026"):
    """Five columns: title, hotel, field, locations, date."""
    return {"jobId": 3138000 + n, "contestNo": f"PUN{n:06d}", "linkedColumn": 0,
            "locationsColumns": [3],
            "column": [f"Assistant Manager {n} ", "Hyatt Regency Pune", "Administrative",
                       f'["{location}"]', posted]}


def _worley_row(n, location="IND-MM-Mumbai"):
    """Three columns: number, title, locations. No date. The title is NOT the first column."""
    return {"jobId": 1229000 + n, "contestNo": f"MUM{n:04d}", "linkedColumn": 1,
            "locationsColumns": [2], "column": [f"MUM{n:04d}", "Field Engineer III",
                                                f'["{location}"]']}


def _schneider_row(n):
    """Two columns: title and number. No location and no date."""
    return {"jobId": 650000 + n, "contestNo": str(263000 + n), "linkedColumn": 0,
            "locationsColumns": [], "column": ["Tanker truck driver", str(263000 + n)]}


def _answer(rows, total, facets=(LOCATION_FACET,), page_size=25):
    return {"requisitionList": rows, "facetResults": list(facets),
            "pagingData": {"currentPageNo": 1, "pageSize": page_size, "totalCount": total}}


@pytest.fixture(autouse=True)
def _fresh_site_cache():
    ats._taleo_sites.clear()
    yield
    ats._taleo_sites.clear()


@pytest.fixture
def zone(monkeypatch):
    """Serve the section page and the search API. `search(page, facet_id)` answers a POST.
    Records every call as ("get", url) or ("post", page number, facet id, headers)."""
    calls = []

    def make(search, section_page=SECTION_PAGE):
        def _get_text(url, timeout=20):
            calls.append(("get", url))
            return section_page

        def _post_json_typed(url, payload, *, headers=None, timeout=20):
            selections = payload["filterSelectionParam"]["searchFilterSelections"]
            location = next(s for s in selections if s["id"] == "LOCATION")["selectedValues"]
            facet = location[0] if location else None
            calls.append(("post", payload["pageNo"], facet, dict(headers or {})))
            answer = search(payload["pageNo"], facet)
            if isinstance(answer, tuple):
                return answer
            return answer, "changed", None, None

        monkeypatch.setattr(ats, "_get_text", _get_text)
        monkeypatch.setattr(ats, "_post_json_typed", _post_json_typed)
        return calls

    return make


def _board(rows, per_page=25, facets=(LOCATION_FACET,), total=None):
    """A section whose India-scoped listing is `rows`."""
    def search(page, facet):
        if facet is None:
            return _answer([_hyatt_row(900 + i, "US-CO-Beaver Creek") for i in range(3)],
                           3385, facets)
        chunk = rows[(page - 1) * per_page: page * per_page]
        return _answer(chunk, total if total is not None else len(rows), facets)
    return search


# --------------------------------------------------------------------------- the request
class TestRequest:
    def test_the_portal_code_comes_from_the_section_page(self, zone):
        calls = zone(_board([_hyatt_row(1)]))
        ats.fetch_taleo(SLUG)
        assert calls[0] == (
            "get", "https://hyatt.taleo.net/careersection/1/jobsearch.ftl?lang=en")

    def test_every_search_names_utc_in_the_tz_header(self, zone):
        """Without the header Taleo answers 500, and with another zone the date column is
        another day: the same row reads Oct 2 in UTC and Oct 3 in GMT+05:30."""
        calls = zone(_board([_hyatt_row(1)]))
        ats.fetch_taleo(SLUG)
        posts = [call for call in calls if call[0] == "post"]
        assert posts and all(call[3] == {"tz": "GMT+00:00"} for call in posts)

    def test_india_is_scoped_by_the_zones_own_facet_id(self, zone):
        calls = zone(_board([_hyatt_row(1)]))
        result = ats.fetch_taleo(SLUG)
        posts = [(call[1], call[2]) for call in calls if call[0] == "post"]
        assert posts == [(1, None), (1, "200001233")]       # one lookup, then the scope
        assert all(job["india_context"] for job in result.jobs)

    def test_the_facet_name_is_matched_exactly_never_as_a_substring(self, zone):
        """The same list holds "India" and "Indiana"."""
        facet = {"id": "LOCATION", "facetValueResults": [
            {"id": "999", "text": "Indiana", "quantity": "53", "level": 2}]}
        calls = zone(_board([_hyatt_row(1)], facets=(facet,)))
        ats.fetch_taleo(SLUG)
        assert all(call[2] is None for call in calls if call[0] == "post")

    def test_the_portal_and_the_facet_are_looked_up_once_per_process(self, zone):
        calls = zone(_board([_hyatt_row(1)]))
        ats.fetch_taleo(SLUG)
        ats.fetch_taleo(SLUG)
        assert sum(1 for call in calls if call[0] == "get") == 1
        assert [(c[1], c[2]) for c in calls if c[0] == "post"] == [
            (1, None), (1, "200001233"), (1, "200001233")]

    def test_an_empty_scope_reads_the_whole_section(self, zone, monkeypatch):
        monkeypatch.setattr("src.config.Config.ATS_TL_LOCATION", "", raising=False)
        calls = zone(lambda page, facet: _answer([_hyatt_row(1, "US-CO-Beaver Creek")], 1))
        result = ats.fetch_taleo(SLUG)
        assert [(c[1], c[2]) for c in calls if c[0] == "post"] == [(1, None)]
        assert result.jobs[0]["india_context"] is False


class TestNoIndiaFacet:
    """A zone where India is not among the 20 largest countries has no facet value for it."""
    FACET = {"id": "LOCATION", "facetValueResults": [
        {"id": "111", "text": "United States", "quantity": "180", "level": 1}]}

    def _rows(self, page):
        return [_hyatt_row(page * 100 + i, "US-CO-Beaver Creek") for i in range(25)]

    def test_the_section_is_read_unscoped_and_the_lookup_is_page_one(self, zone):
        calls = zone(lambda page, facet: _answer(self._rows(page), 60, (self.FACET,)))
        result = ats.fetch_taleo(SLUG)
        assert [(c[1], c[2]) for c in calls if c[0] == "post"] == [
            (1, None), (2, None), (3, None)]             # no request is spent twice
        assert len(result.jobs) == 75 and result.outcome == "changed"
        assert not any(job["india_context"] for job in result.jobs)

    def test_a_later_page_of_the_same_walk_does_not_look_again(self, zone):
        calls = zone(lambda page, facet: _answer(self._rows(page), 60, (self.FACET,)))
        ats.fetch_taleo(SLUG, start_offset=0, max_pages_override=1)
        ats.fetch_taleo(SLUG, start_offset=1, max_pages_override=1)
        assert [(c[1], c[2]) for c in calls if c[0] == "post"] == [(1, None), (2, None)]


# --------------------------------------------------------------------------- one row
class TestRow:
    def test_a_row_with_a_date_column(self, zone):
        zone(_board([_hyatt_row(2454)]))
        company, jobs, etag = ats.fetch_taleo(SLUG)
        job = jobs[0]
        assert company == "" and etag is None        # "Job Search" is not a company name
        assert job["id"] == 3140454 and job["title"] == "Assistant Manager 2454"
        assert job["location"] == "IN-MH-Pune"
        assert job["structured_places"] == [{"name": "Pune", "country": "IN"}]
        assert job["published"] == datetime(2026, 10, 2, tzinfo=timezone.utc)
        assert job["source_posted_value"] == "Oct 2, 2026"
        assert job["publication_precision"] == "day"
        assert job["url"] == ("https://hyatt.taleo.net/careersection/1/jobdetail.ftl"
                              "?job=PUN002454&lang=en")
        assert job["_detail_spec"] == {"provider": "taleo", "slug": SLUG, "id": "PUN002454",
                                       "date_from_detail": False}

    def test_the_title_is_the_linked_column_not_the_first(self, zone):
        zone(_board([_worley_row(1)]))
        job = ats.fetch_taleo("worleyparsons/ext").jobs[0]
        assert job["title"] == "Field Engineer III"
        assert job["structured_places"] == [{"name": "Mumbai", "country": "IN"}]

    def test_a_row_without_a_date_column_waits_for_the_job_page(self, zone):
        zone(_board([_worley_row(1)]))
        job = ats.fetch_taleo("worleyparsons/ext").jobs[0]
        assert job["published"] is None and job["source_posted_value"] is None
        assert job["_detail_spec"]["date_from_detail"] is True

    def test_the_date_is_found_by_its_shape_wherever_it_is(self, zone):
        row = _hyatt_row(1)
        row["column"] = ["Oct 2, 2026", "Hyatt Regency Pune", row["column"][0],
                         row["column"][3], "Administrative"]
        row["linkedColumn"], row["locationsColumns"] = 2, [3]
        zone(_board([row]))
        job = ats.fetch_taleo(SLUG).jobs[0]
        assert job["title"] == "Assistant Manager 1"
        assert job["published"] == datetime(2026, 10, 2, tzinfo=timezone.utc)

    def test_a_row_with_no_location_column_has_no_location(self, zone):
        zone(_board([_schneider_row(1)]))
        job = ats.fetch_taleo("schneider/1").jobs[0]
        assert job["location"] == "" and job["structured_places"] == []

    def test_a_requisition_number_is_escaped_in_the_url(self, zone):
        row = _hyatt_row(1)
        row["contestNo"] = "R&D 12/3"
        zone(_board([row]))
        assert ats.fetch_taleo(SLUG).jobs[0]["url"].endswith("?job=R%26D%2012%2F3&lang=en")

    def test_a_row_without_any_id_gets_no_url(self, zone):
        row = _hyatt_row(1)
        row["jobId"], row["contestNo"] = None, None
        zone(_board([row]))
        assert ats.fetch_taleo(SLUG).jobs[0]["url"] == ""

    def test_a_named_company_title_is_kept(self, zone):
        zone(_board([_hyatt_row(1)]),
             section_page=SECTION_PAGE.replace("Job Search", "University of Colorado"))
        assert ats.fetch_taleo("cu/2").company == "University of Colorado"


class TestPlaces:
    @pytest.mark.parametrize("raw,expected", [
        (["IN-MH-Pune"], [{"name": "Pune", "country": "IN"}]),
        (["IND-MM-Navi Mumbai"], [{"name": "Navi Mumbai", "country": "IN"}]),
        (["United States-Florida-Miami"], [{"name": "Miami", "country": "United States"}]),
        (["US-NC-Winston-Salem"], [{"name": "Winston-Salem", "country": "US"}]),
        (["Aurora"], [{"name": "Aurora"}]),
        (["Multiple Locations"], [{"name": "Multiple Locations"}]),
        (["IN-MH-Pune", "US-TX-Austin"], [{"name": "Pune", "country": "IN"},
                                          {"name": "Austin", "country": "US"}]),
        ([], []),
    ])
    def test_the_three_country_spellings(self, raw, expected):
        assert ats._taleo_places(raw) == expected

    def test_the_gate_reads_them(self):
        from src.pipeline.location_contract import parse_location

        def verdict(raw, context=False):
            return parse_location("; ".join(raw), structured_places=ats._taleo_places(raw),
                                  india_context=context,
                                  location_source="listing").india_eligibility

        assert verdict(["IN-MH-Pune"]) == "eligible"
        assert verdict(["IND-MM-Mumbai"]) == "eligible"
        assert verdict(["United States-Florida-Miami"]) == "ineligible"
        assert verdict(["Aurora"]) == "unknown"
        # Under the zone's India facet a row with no readable place is still an India row.
        assert verdict([], context=True) == "eligible"


# --------------------------------------------------------------------------- paging
class TestPaging:
    def test_408_rows_for_a_total_of_409_are_walked_to_the_end(self, zone):
        """Measured on Hyatt: 17 pages, 24 rows on each, `totalCount` 409."""
        rows = [_hyatt_row(i) for i in range(408)]
        calls = zone(_board(rows, per_page=24, total=409))
        result = ats.fetch_taleo(SLUG)
        scoped = [c[1] for c in calls if c[0] == "post" and c[2]]
        assert scoped == list(range(1, 18))
        assert len(result.jobs) == 408 and result.outcome == "changed"
        assert result.metadata["terminal"] is True and result.metadata["next_offset"] is None
        assert result.metadata["reported_total"] == 409

    def test_one_page_returns_a_continuation(self, zone):
        zone(_board([_hyatt_row(i) for i in range(408)], per_page=24, total=409))
        result = ats.fetch_taleo(SLUG, start_offset=3, max_pages_override=1)
        assert len(result.jobs) == 24 and result.outcome == "changed"
        assert result.jobs[0]["id"] == 3138000 + 72          # page four
        assert result.metadata["next_offset"] == 4 and result.metadata["terminal"] is False

    def test_the_last_page_is_terminal(self, zone):
        zone(_board([_hyatt_row(i) for i in range(408)], per_page=24, total=409))
        result = ats.fetch_taleo(SLUG, start_offset=16, max_pages_override=1)
        assert len(result.jobs) == 24 and result.metadata["terminal"] is True

    def test_142_rows_for_a_total_of_155_end_on_an_empty_seventh_page(self, zone):
        """Measured on Worley: pages of 25, 25, 24, 25, 25, 18 and 0 rows."""
        sizes = [25, 25, 24, 25, 25, 18, 0]

        def search(page, facet):
            if facet is None:
                return _answer([_worley_row(9000)], 1125)
            before = sum(sizes[:page - 1])
            return _answer([_worley_row(before + i) for i in range(sizes[page - 1])], 155)
        calls = zone(search)
        result = ats.fetch_taleo("worleyparsons/ext")
        assert [c[1] for c in calls if c[0] == "post" and c[2]] == [1, 2, 3, 4, 5, 6, 7]
        assert len(result.jobs) == 142 and result.outcome == "changed"
        assert result.metadata["terminal"] is True

    def test_an_empty_page_inside_the_total_does_not_end_the_walk(self, zone):
        def search(page, facet):
            rows = [] if page == 2 else [_hyatt_row(page * 100 + i) for i in range(25)]
            return _answer(rows, 75)
        calls = zone(search)
        result = ats.fetch_taleo(SLUG)
        assert [c[1] for c in calls if c[0] == "post" and c[2]] == [1, 2, 3]
        assert len(result.jobs) == 50 and result.metadata["terminal"] is True

    @pytest.mark.parametrize("paging", [
        None, {}, {"pageSize": 25}, {"totalCount": 60}, {"pageSize": 0, "totalCount": 60},
        {"pageSize": "25", "totalCount": 60}, {"pageSize": 25, "totalCount": None}])
    def test_an_answer_without_a_total_and_a_page_size_is_a_broken_read(self, zone, paging):
        """The walk ends on the arithmetic of these two numbers and on nothing else."""
        def search(page, facet):
            answer = _answer([_hyatt_row(1)], 60)
            answer["pagingData"] = paging
            return answer
        zone(search)
        result = ats.fetch_taleo(SLUG)
        assert result.outcome == "failed" and result.failure_kind == "schema"

    def test_a_row_repeated_on_a_later_page_is_kept_once(self, zone):
        """A row can move down by one place between two requests of one walk."""
        rows = [_hyatt_row(i) for i in range(50)]

        def search(page, facet):
            chunk = rows[:25] if page == 1 else rows[24:50]
            return _answer(chunk[:25], 50)
        zone(search)
        result = ats.fetch_taleo(SLUG)
        assert len(result.jobs) == 49 and result.outcome == "changed"
        assert len({job["id"] for job in result.jobs}) == 49


class TestKeptRowList:
    """Measured on Worley 2026-10-03. The search honours `pageSize`, the zone keeps the row
    list of a page for about five minutes, and the key ignores the page size. A plain request
    of page two can then get rows 101-200 instead of rows 26-50. The answer still states
    `pageSize: 25`."""
    ROWS = [_hyatt_row(i) for i in range(138)]       # every row has its own title

    def _zone(self, zone, kept_tries, page=2):
        """Page `page` is answered with the kept 100-row list for the first `kept_tries`."""
        state = {"asked": 0}

        def search(number, facet):
            if facet is None:
                return _answer([_worley_row(9000)], 1125)
            if number == page:
                state["asked"] += 1
                if state["asked"] <= kept_tries:
                    return _answer(self.ROWS[100:138], 138)      # 38 rows, states 25
            return _answer(self.ROWS[(number - 1) * 25: number * 25], 138)
        return zone(search)

    def test_the_fetcher_never_sends_a_page_size(self):
        assert "pageSize" not in ats._taleo_body(2, "55560483405")

    def test_a_page_with_more_rows_than_its_stated_size_is_asked_again(self, zone):
        calls = self._zone(zone, kept_tries=2)
        result = ats.fetch_taleo("worleyparsons/ext", start_offset=1, max_pages_override=1)
        assert [c[1] for c in calls if c[0] == "post" and c[2]] == [2, 2, 2]
        assert [job["id"] for job in result.jobs] == [3138000 + i for i in range(25, 50)]
        assert result.outcome == "changed" and result.metadata["next_offset"] == 2

    def test_a_page_that_stays_too_large_fails_and_is_not_counted(self, zone):
        """Its rows are other rows of the section. Taking them would skip rows 26-50."""
        calls = self._zone(zone, kept_tries=99)
        result = ats.fetch_taleo("worleyparsons/ext", start_offset=1, max_pages_override=1)
        assert [c[1] for c in calls if c[0] == "post" and c[2]] == [2] * ats._TALEO_PAGE_TRIES
        assert result.jobs == []
        assert result.outcome == "failed" and result.failure_kind == "transient"

    def test_in_a_whole_walk_the_rows_before_it_are_kept_as_a_partial(self, zone):
        self._zone(zone, kept_tries=99)
        result = ats.fetch_taleo("worleyparsons/ext")
        assert len(result.jobs) == 25
        assert result.outcome == "partial" and result.failure_kind == "transient"
        assert result.metadata["next_offset"] == 1          # page two is asked again later

    def test_a_too_large_page_one_is_refused_as_well(self, zone):
        calls = self._zone(zone, kept_tries=1, page=1)
        result = ats.fetch_taleo("worleyparsons/ext", max_pages_override=1)
        assert [c[1] for c in calls if c[0] == "post" and c[2]] == [1, 1]
        assert len(result.jobs) == 25

    def test_the_rows_of_a_refused_answer_are_still_archived(self, zone, archive_spool):
        self._zone(zone, kept_tries=1)
        ats.fetch_taleo("worleyparsons/ext", start_offset=1, max_pages_override=1)
        stored = [row["item"]["jobId"] for row in archive_spool.rows()]
        assert 3138000 + 137 in stored and 3138000 + 25 in stored


class TestPagingLimits:
    def test_the_page_cap_is_a_visible_partial(self, zone, monkeypatch):
        monkeypatch.setattr("src.config.Config.ATS_MAX_PAGES_PER_BOARD", 2, raising=False)
        zone(_board([_hyatt_row(i) for i in range(500)]))
        result = ats.fetch_taleo(SLUG)
        assert len(result.jobs) == 50
        assert result.outcome == "partial" and result.failure_kind == "capacity"

    def test_a_later_page_failure_keeps_the_rows_already_read(self, zone):
        def search(page, facet):
            if facet and page == 2:
                return None, "failed", "rate_limited", 77
            return _board([_hyatt_row(i) for i in range(60)])(page, facet)
        zone(search)
        result = ats.fetch_taleo(SLUG)
        assert len(result.jobs) == 25
        assert result.outcome == "partial" and result.failure_kind == "rate_limited"
        assert result.metadata["next_offset"] == 1


# --------------------------------------------------------------------------- health verdict
class TestHealthVerdict:
    def test_a_board_that_is_not_zone_and_section_is_a_catalog_error(self, zone):
        zone(_board([]))
        result = ats.fetch_taleo("hyatt")
        assert result.outcome == "failed" and result.failure_kind == "configuration"

    def test_a_section_with_no_portal_code_is_a_catalog_error(self, zone):
        """Measured: a section that is not a public job search answers 200 with a 1.5 KB
        shell. The zone is alive; the board row names the wrong section."""
        zone(_board([]), section_page="<html><title>Job Search</title></html>")
        result = ats.fetch_taleo("hyatt/99")
        assert result.outcome == "failed" and result.failure_kind == "configuration"
        assert "hyatt/99" not in ats._taleo_sites          # a failure is never cached

    def test_an_unreachable_zone_is_transient(self, zone, monkeypatch):
        zone(_board([]))
        monkeypatch.setattr(ats, "_get_text", lambda url, timeout=20: None)
        result = ats.fetch_taleo("nozone/1")
        assert result.outcome == "failed" and result.failure_kind == "transient"

    def test_a_section_with_no_india_rows_is_an_empty_success(self, zone):
        zone(_board([]))
        result = ats.fetch_taleo(SLUG)
        assert result.outcome == "changed" and result.jobs == []
        assert result.metadata["terminal"] is True

    @pytest.mark.parametrize("body", [{}, {"requisitionList": None}, ["a list"], "text"])
    def test_an_answer_without_the_row_list_is_a_broken_read(self, zone, body):
        zone(lambda page, facet: body)
        result = ats.fetch_taleo(SLUG)
        assert result.outcome == "failed" and result.failure_kind == "schema"

    @pytest.mark.parametrize("failure", ["rate_limited", "policy", "transient"])
    def test_a_failed_lookup_keeps_its_cause(self, zone, failure):
        zone(lambda page, facet: (None, "failed", failure, 44))
        result = ats.fetch_taleo(SLUG)
        assert result.outcome == "failed" and result.failure_kind == failure
        assert result.retry_after_at == 44


# --------------------------------------------------------------------------- the detail step
def _job_page(fields):
    encoded = ",".join("'" + urllib.parse.quote(str(v), safe="!*") + "'" for v in fields)
    return ("<html><script>api.fillList('requisitionDescriptionInterface', 'descRequisition', "
            f"[{encoded}]);</script></html>")


WORLEY_FIELDS = ["1229583", "true", "1229583", "Field Engineer III", "MUM02T3", "Worley",
                 "Worley", "IND-MM-Mumbai", "IND-MM-Mumbai", "Construction", "Full-time",
                 "Oct 1, 2026", "Oct 1, 2026", "Oct 31, 2026", "Oct 31, 2026",
                 "!*!<p>You will supervise site construction. 7+ years of experience.</p>",
                 "!*!<p>You will supervise site construction. 7+ years of experience.</p>",
                 "!*!<p>Degree in civil engineering.</p>", "!*!", "1229583"]


@pytest.fixture
def job_page(monkeypatch):
    calls = []

    def make(page):
        def _get_text(url, timeout=20):
            calls.append(url)
            return page
        monkeypatch.setattr(ats, "_get_text", _get_text)
        return calls

    return make


class TestDetail:
    SPEC = {"provider": "taleo", "slug": "worleyparsons/ext", "id": "MUM02T3",
            "date_from_detail": True}

    def test_it_reads_the_job_page_of_the_section(self, job_page):
        calls = job_page(_job_page(WORLEY_FIELDS))
        ats.fetch_ats_detail(self.SPEC)
        assert calls == ["https://worleyparsons.taleo.net/careersection/ext/jobdetail.ftl"
                         "?job=MUM02T3&lang=en"]

    def test_the_description_is_the_rich_text_parts_once_each(self, job_page):
        job_page(_job_page(WORLEY_FIELDS))
        update, status = ats.fetch_ats_detail(self.SPEC)
        assert status == "complete"
        text = update["role_evidence_raw"]
        assert text.count("supervise site construction") == 1      # the pair is one part
        assert "Degree in civil engineering" in text
        assert update["role_evidence_source"] == "taleo_description"
        assert update["experience"] and update["experience_source"] == "jd_numeric"

    def test_the_posting_date_is_the_earlier_date_not_the_unposting_date(self, job_page):
        today = datetime.now(timezone.utc)
        posted = (today - timedelta(days=1)).strftime("%b %d, %Y").replace(" 0", " ")
        closing = (today + timedelta(days=29)).strftime("%b %d, %Y").replace(" 0", " ")
        fields = [f for f in WORLEY_FIELDS if not f.startswith("Oct ")] + [closing, posted]
        job_page(_job_page(fields))
        update, _status = ats.fetch_ats_detail(self.SPEC)
        assert update["published"].date() == (today - timedelta(days=1)).date()
        assert update["source_posted_value"] == posted
        assert update["publication_provenance"] == "taleo.job_page_posting_date"

    def test_a_page_with_only_a_future_date_has_no_posting_date(self, job_page):
        closing = (datetime.now(timezone.utc) + timedelta(days=29)).strftime("%b %d, %Y")
        fields = [f for f in WORLEY_FIELDS if not f.startswith("Oct ")] + [closing]
        job_page(_job_page(fields))
        update, status = ats.fetch_ats_detail(self.SPEC)
        assert status == "complete" and update["published"] is None

    def test_a_date_with_a_time_is_read_as_its_date(self, job_page):
        fields = [f for f in WORLEY_FIELDS if not f.startswith("Oct ")] + ["Oct 2, 2025, 4:49:33 PM"]
        job_page(_job_page(fields))
        update, _status = ats.fetch_ats_detail(self.SPEC)
        assert update["published"] == datetime(2025, 10, 2, tzinfo=timezone.utc)

    def test_a_row_that_had_a_list_date_keeps_it(self, job_page):
        """Measured on Hyatt: the job page has no date at all, the list has one."""
        job_page(_job_page(WORLEY_FIELDS))
        update, _status = ats.fetch_ats_detail(dict(self.SPEC, date_from_detail=False))
        assert "published" not in update and "source_posted_value" not in update

    def test_a_page_that_describes_no_requisition_is_permanent(self, job_page):
        job_page("<html><body>The job is no longer available.</body></html>")
        assert ats.fetch_ats_detail(self.SPEC) == (None, "permanent")

    def test_an_unreachable_page_is_retried(self, job_page):
        job_page(None)
        assert ats.fetch_ats_detail(self.SPEC) == (None, "retry")


# --------------------------------------------------------------------------- the archive
class TestArchive:
    def test_every_row_is_archived_as_the_zone_sent_it(self, zone, archive_spool):
        rows = [_hyatt_row(1), _hyatt_row(2, "US-CO-Beaver Creek")]
        zone(_board(rows))
        ats.fetch_taleo(SLUG)
        stored = [row for row in archive_spool.rows() if row["item"] in rows]
        assert [row["item"] for row in stored] == rows
        assert {row["source"] for row in stored} == {"taleo.net"}
        assert {row["board"] for row in stored} == {f"tl:{SLUG}"}

    def test_the_job_page_fields_are_archived_as_a_detail(self, job_page, archive_spool):
        job_page(_job_page(WORLEY_FIELDS))
        ats.fetch_ats_detail(TestDetail.SPEC)
        stored = archive_spool.rows()
        assert len(stored) == 1 and stored[0]["kind"] == "detail"
        assert stored[0]["item"]["id"] == "MUM02T3"
        assert "Oct 1, 2026" in stored[0]["item"]["fields"]


# --------------------------------------------------------------------------- the POST helper
class TestTypedPost:
    def test_every_post_passes_the_dispatcher_gate(self, monkeypatch):
        from src.dispatch.request_gate import request_scope

        class Response:
            status = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            @staticmethod
            def read(_size=-1):
                return b'{"requisitionList": []}'

        sent = []

        def urlopen(request, **_kwargs):
            sent.append((request.get_method(), dict(request.header_items()), request.data))
            return Response()

        monkeypatch.setattr(ats.urllib.request, "urlopen", urlopen)
        admitted = []
        with request_scope(lambda: admitted.append(1), first_already_admitted=True):
            first = ats._post_json_typed("https://x/1", {"pageNo": 1}, headers={"tz": "GMT+00:00"})
            ats._post_json_typed("https://x/2", {"pageNo": 2})
        assert first == ({"requisitionList": []}, "changed", None, None)
        assert admitted == [1]
        method, headers, data = sent[0]
        assert method == "POST" and headers.get("Tz") == "GMT+00:00"
        assert data == b'{"pageNo": 1}'

    @pytest.mark.parametrize("code,failure", [(429, "rate_limited"), (404, "absent"),
                                               (403, "policy"), (500, "transient")])
    def test_a_status_becomes_a_typed_failure(self, monkeypatch, code, failure):
        import urllib.error

        def urlopen(request, **_kwargs):
            raise urllib.error.HTTPError(request.full_url, code, "x", {"Retry-After": "30"}, None)

        monkeypatch.setattr(ats.urllib.request, "urlopen", urlopen)
        data, outcome, kind, _retry = ats._post_json_typed("https://x", {})
        assert (data, outcome, kind) == (None, "failed", failure)


def test_taleo_is_registered_in_every_platform_table():
    from src.pipeline.freshness import POLICIES
    from src.pipeline.quality import is_ats_source
    from src.reporting.source_coverage import adapter_family
    from src.sources.description_capabilities import SELECTIVE_DETAIL, description_capability

    assert ats.FETCHERS["tl"] is ats.fetch_taleo
    assert ats.ATS_NAME["tl"] == "taleo" and ats.ATS_SOURCE["tl"] == "taleo.net"
    assert "tl" in ats.OFFSET_PAGED
    assert POLICIES["taleo.net"].precision == "day"
    assert description_capability("taleo") == SELECTIVE_DETAIL
    assert is_ats_source("taleo.net") is True
    assert adapter_family("taleo.net") == "ats"
