"""Unit coverage for the per-ATS fetchers in src.sources.ats.

There was NO tests/unit/sources/ before this file — all ten fetchers were untested, which
is how the Ashby `publishedDate`/`publishedAt` bug (every Ashby job undeliverable) and the
issues below shipped unnoticed. These tests pin the two failure modes that are silent in
production, because neither raises and neither shows up in a job count you'd eyeball:

  1. URL COLLAPSE — a fallback URL that is board-unique instead of job-unique. job _id is
     md5(url), so every posting hashes to the same _id, within-batch dedup keeps one, and a
     whole company's board becomes a single posting.
  2. TRUNCATION — a single fixed-size page with no offset/page loop, so a large board is
     cut off at the page size with no error.

Every fetcher is driven through a stubbed HTTP layer; no network is touched.
"""
import pytest
from urllib.parse import parse_qs, urlparse
from datetime import datetime, timedelta, timezone
from io import BytesIO

from src.sources import ats


def test_etag_http_returns_every_hidden_request_to_dispatch_broker(monkeypatch):
    """The outer claim pays for request one; page/metadata requests pay separately."""
    broker_calls = []

    class Response:
        status = 200
        headers = {"ETag": '"v1"'}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def read(_size=-1):
            return b"{}"

    monkeypatch.setattr(ats.urllib.request, "urlopen", lambda *_a, **_k: Response())
    from src.dispatch.request_gate import request_scope
    with request_scope(lambda: broker_calls.append("admitted"), first_already_admitted=True):
        assert ats._get_text_with_etag("https://example.test/page/1")[2] == "changed"
        assert ats._get_text_with_etag("https://example.test/page/2")[2] == "changed"

    assert broker_calls == ["admitted"]


def test_lever_walks_4056_rows_as_17_bounded_pages(monkeypatch):
    calls = []

    def page(url, etag=None):
        query = parse_qs(urlparse(url).query)
        limit = int(query["limit"][0])
        offset = int(query["skip"][0])
        calls.append((offset, limit))
        size = max(0, min(limit, 4056 - offset))
        rows = [{"id": f"j{offset + i}", "text": f"Job {offset + i}",
                 "hostedUrl": f"https://jobs/{offset + i}",
                 "categories": {"location": "India"}, "createdAt": 1}
                for i in range(size)]
        return rows, "etag-new", "changed", None, None

    monkeypatch.setattr(ats, "_get_text_with_etag", page)
    result = ats.fetch_lever("large")
    assert len(result.jobs) == 4056
    assert result.metadata["page_count"] == 17
    assert calls[0] == (0, 250) and calls[-1] == (4000, 250)
    assert result.metadata["terminal"] is True


def test_smartrecruiters_one_page_returns_a_continuation_not_capacity_partial(monkeypatch):
    def page(url, etag=None):
        offset = int(parse_qs(urlparse(url).query)["offset"][0])
        rows = [{"id": f"p{offset + i}", "name": "Engineer",
                 "location": {"country": "in"}, "releasedDate": "2026-09-20"}
                for i in range(100)]
        return {"content": rows, "totalFound": 534}, "v2", "changed", None, None

    monkeypatch.setattr(ats, "_get_text_with_etag", page)
    result = ats.fetch_smartrecruiters(
        "large", start_offset=200, max_pages_override=1, known_total=534)
    assert len(result.jobs) == 100 and result.outcome == "changed"
    assert result.metadata["next_offset"] == 300
    assert result.metadata["reported_total"] == 534


class _ChunkedResponse:
    def __init__(self, body, *, chunk_size=7, status=200, etag='"v1"'):
        self._body = BytesIO(body)
        self._chunk_size = chunk_size
        self.status = status
        self.headers = {"ETag": etag}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        return self._body.read(min(size, self._chunk_size))


class TestStreamingJsonArray:
    def test_decodes_objects_across_network_chunk_boundaries(self, monkeypatch):
        response = _ChunkedResponse(
            b'{"apiVersion":1,"jobs":[{"id":"a","title":"One"},'
            b'{"id":"b","title":"Two"}],"meta":{"count":2}}')
        monkeypatch.setattr(ats.urllib.request, "urlopen", lambda *_a, **_k: response)

        rows, etag, outcome, failure, retry_at = ats._stream_json_array_with_etag(
            "https://example.invalid/jobs", "jobs")

        assert [row["id"] for row in rows] == ["a", "b"]
        assert (etag, outcome, failure, retry_at) == ('"v1"', "changed", None, None)

    def test_rejects_one_oversized_object_without_buffering_the_response(self, monkeypatch):
        response = _ChunkedResponse(
            b'{"jobs":[{"id":"a","description":"0123456789"}]}', chunk_size=4)
        monkeypatch.setattr(ats.urllib.request, "urlopen", lambda *_a, **_k: response)

        rows, _etag, outcome, failure, _retry_at = ats._stream_json_array_with_etag(
            "https://example.invalid/jobs", "jobs", max_object_bytes=24)

        assert rows == []
        assert (outcome, failure) == ("partial", "posting_too_large")

    def test_item_handler_retains_only_selected_objects(self, monkeypatch):
        response = _ChunkedResponse(
            b'{"jobs":[{"id":"keep"},{"id":"drop"},{"id":"keep2"}]}', chunk_size=5)
        monkeypatch.setattr(ats.urllib.request, "urlopen", lambda *_a, **_k: response)
        rows, _etag, outcome, failure, _retry = ats._stream_json_array_with_etag(
            "https://example.invalid/jobs", "jobs",
            item_handler=lambda row: row if row["id"].startswith("keep") else None)
        assert [row["id"] for row in rows] == ["keep", "keep2"]
        assert (outcome, failure) == ("changed", None)

    def test_discarded_rows_are_not_charged_to_the_unit_budget(self, monkeypatch):
        """Ashby's reservation is bounded (8 MiB); a big global board must still fit because
        foreign rows leave memory as soon as they are decoded."""
        from src.dispatch.request_gate import request_scope
        foreign = b",".join(b'{"id":"drop%d","pad":"%s"}' % (i, b"x" * 200) for i in range(50))
        response = _ChunkedResponse(
            b'{"jobs":[' + foreign + b',{"id":"keep"}]}', chunk_size=64)
        monkeypatch.setattr(ats.urllib.request, "urlopen", lambda *_a, **_k: response)
        with request_scope(lambda: None, decoded_limit=2048):
            rows, _etag, outcome, failure, _retry = ats._stream_json_array_with_etag(
                "https://example.invalid/jobs", "jobs",
                item_handler=lambda row: row if row["id"] == "keep" else None)
        assert [row["id"] for row in rows] == ["keep"]
        assert (outcome, failure) == ("changed", None)

    def test_retained_rows_past_the_limit_are_kept_as_a_visible_partial(self, monkeypatch):
        from src.dispatch.request_gate import request_scope
        kept = b",".join(b'{"id":"k%d","pad":"%s"}' % (i, b"x" * 200) for i in range(20))
        response = _ChunkedResponse(b'{"jobs":[' + kept + b']}', chunk_size=64)
        monkeypatch.setattr(ats.urllib.request, "urlopen", lambda *_a, **_k: response)
        with request_scope(lambda: None, decoded_limit=1500):
            rows, _etag, outcome, failure, _retry = ats._stream_json_array_with_etag(
                "https://example.invalid/jobs", "jobs")
        assert 0 < len(rows) < 20, "rows already accepted still flow onward"
        assert (outcome, failure) == ("partial", "response_too_large")


# --------------------------------------------------------------- helpers
@pytest.fixture
def stub_http(monkeypatch):
    """Route the module's HTTP helpers at a dict of {url_substring: payload}."""
    calls = []

    def make(routes):
        def _get_json(url, timeout=20, retries=1, etag=None):
            calls.append(url)
            for frag, payload in routes.items():
                if frag in url:
                    return payload() if callable(payload) else payload
            return None

        def _get_text_with_etag(url, timeout=20, etag=None):
            calls.append(url)
            for frag, payload in routes.items():
                if frag in url:
                    return ((payload() if callable(payload) else payload), None,
                            "changed", None, None)
            return None, None, "failed", "transient", None

        def _post_json_body(url, payload_body, timeout=15):
            calls.append(url)
            for frag, payload in routes.items():
                if frag in url:
                    return payload() if callable(payload) else payload
            return None

        def _stream_json_array_with_etag(url, array_key, **kwargs):
            calls.append(url)
            for frag, payload in routes.items():
                if frag in url:
                    value = payload() if callable(payload) else payload
                    return list((value or {}).get(array_key) or []), None, "changed", None, None
            return [], None, "failed", "transient", None

        monkeypatch.setattr(ats, "_get_json", _get_json)
        monkeypatch.setattr(ats, "_get_text_with_etag", _get_text_with_etag)
        monkeypatch.setattr(ats, "_stream_json_array_with_etag", _stream_json_array_with_etag)
        monkeypatch.setattr(ats, "_post_json_body", _post_json_body)
        monkeypatch.setattr(ats, "_get_text", lambda url, timeout=20: routes.get("__html__"))
        return calls

    return make


def urls_of(result):
    assert result is not None, "fetcher returned None"
    _name, jobs, _etag = result
    return [j["url"] for j in jobs]


# --------------------------------------------------------------- _uniq_url
class TestUniqUrl:
    def test_prefers_the_real_url(self):
        assert ats._uniq_url("https://x.com/job/1", "9", lambda i: f"built/{i}") == "https://x.com/job/1"

    def test_builds_from_id_when_primary_missing(self):
        assert ats._uniq_url(None, "9", lambda i: f"built/{i}") == "built/9"

    def test_empty_when_no_id(self):
        # "" is the SAFE failure: the adapter skips falsy urls, costing one posting.
        assert ats._uniq_url(None, None, lambda i: f"built/{i}") == ""
        assert ats._uniq_url("", "", lambda i: f"built/{i}") == ""

    def test_literal_none_id_is_not_a_url(self):
        # f-string interpolation of a missing key yields the string "None" -> board-constant
        assert ats._uniq_url(None, "None", lambda i: f"built/{i}") == ""
        assert ats._uniq_url(None, None, lambda i: f"built/{i}") == ""


# --------------------------------------------------------------- URL collapse
class TestBoardCollapse:
    """A board whose postings lack ids must lose those postings, never the whole board."""

    def test_zoho_missing_url_uses_per_job_id(self, stub_http):
        stub_http({"zohorecruit.com": {"data": [
            {"Posting_Title": "Backend Engineer", "City": "Pune", "id": "111", "Date_Opened": "01/07/2026"},
            {"Posting_Title": "Frontend Engineer", "City": "Pune", "id": "222", "Date_Opened": "01/07/2026"},
        ]}})
        got = urls_of(ats.fetch_zoho("acme"))
        assert len(set(got)) == 2, f"board collapsed to one url: {got}"
        assert all("111" in u or "222" in u for u in got)

    def test_zoho_no_url_and_no_id_drops_only_that_job(self, stub_http):
        stub_http({"zohorecruit.com": {"data": [
            {"Posting_Title": "A", "City": "Pune", "id": "111"},
            {"Posting_Title": "B", "City": "Pune"},          # no $url, no id
        ]}})
        got = urls_of(ats.fetch_zoho("acme"))
        assert got[0] and "111" in got[0]
        assert got[1] == "", "must be falsy so the adapter skips just this posting"

    def test_keka_missing_id_does_not_collapse(self, stub_http):
        stub_http({
            "__html__": "portal 12345678-1234-1234-1234-123456789abc here",
            "embedjobs": [{"title": "A", "id": "1"}, {"title": "B"}, {"title": "C", "id": "3"}],
        })
        got = urls_of(ats.fetch_keka("acme"))
        assert got[1] == "", "missing id previously produced '.../jobdetails/None'"
        assert len({u for u in got if u}) == 2

    def test_greythr_missing_id_does_not_collapse(self, stub_http):
        stub_http({"greythr.com": {"data": [
            {"title": "A", "slug": "a-1"}, {"title": "B"}, {"title": "C", "id": "c-3"}]}})
        got = urls_of(ats.fetch_greythr("acme"))
        assert got[1] == ""
        assert len({u for u in got if u}) == 2

    def test_breezy_missing_id_does_not_collapse(self, stub_http):
        stub_http({"breezy.hr": [
            {"name": "A", "_id": "1"}, {"name": "B"}, {"name": "C", "url": "https://x/c"}]})
        got = urls_of(ats.fetch_breezy("acme"))
        assert got[1] == "", "missing _id previously produced the board-constant '.../p/'"
        assert len({u for u in got if u}) == 2


# --------------------------------------------------------------- Zoho dates
class TestZohoDateOrder:
    """Date_Opened is a bare d/m/Y with no locale marker. Guessing wrong mis-dates by up to
    ~11 months, and a fresh job read as stale is dropped by the delivery freshness gate."""

    def test_unambiguous_ddmm_board_pins_ddmm(self):
        rows = [{"Date_Opened": "19/03/2024"}, {"Date_Opened": "01/07/2026"}]
        order = ats._zoho_date_order(rows)
        assert ats._zoho_date("01/07/2026", order) == datetime(2026, 7, 1, tzinfo=timezone.utc)

    def test_unambiguous_mmdd_board_pins_mmdd(self):
        # the one live sample observed: '03/19/2024' -> March 19, so this tenant is MM/DD
        rows = [{"Date_Opened": "03/19/2024"}, {"Date_Opened": "01/07/2026"}]
        order = ats._zoho_date_order(rows)
        assert ats._zoho_date("01/07/2026", order) == datetime(2026, 1, 7, tzinfo=timezone.utc)

    def test_wholly_ambiguous_board_stays_unresolved(self):
        order = ats._zoho_date_order([{"Date_Opened": "01/07/2026"}])
        assert order is None
        assert ats._zoho_date("01/07/2026", order) is None

    def test_one_unambiguous_row_pins_the_whole_board(self, stub_http):
        stub_http({"zohorecruit.com": {"data": [
            {"Posting_Title": "A", "id": "1", "Date_Opened": "03/19/2024"},   # only MM/DD works
            {"Posting_Title": "B", "id": "2", "Date_Opened": "02/05/2026"},   # ambiguous
        ]}})
        _n, jobs, _e = ats.fetch_zoho("acme")
        assert jobs[1]["published"] == datetime(2026, 2, 5, tzinfo=timezone.utc)

    def test_unparseable_date_is_none_never_now(self):
        assert ats._zoho_date("not-a-date") is None
        assert ats._zoho_date(None) is None


# --------------------------------------------------------------- SmartRecruiters duties
def test_smartrecruiters_defers_duties_even_when_board_experience_is_present(monkeypatch):
    from src.config import Config
    monkeypatch.setattr(Config, "ATS_SR_MAX_DETAIL_FETCHES", 1, raising=False)
    monkeypatch.setattr(ats.time, "sleep", lambda *_: None)
    summary = {
        "content": [{
            "id": "p1", "name": "Backend Engineer",
            "location": {"city": "Pune", "country": "in"},
            "experienceLevel": {"label": "Entry-level"},
        }],
        "totalFound": 1,
    }
    monkeypatch.setattr(ats, "_get_text_with_etag",
                        lambda *a, **k: (summary, None, "changed", None, None))
    monkeypatch.setattr(ats, "_get_json", lambda *a, **k: {
        "jobAd": {"sections": {"jobDescription": {
            "text": "Responsibilities: Build payment APIs."
        }}}
    })
    _name, jobs, _etag = ats.fetch_smartrecruiters("acme")
    assert jobs[0]["_detail_spec"] == {
        "provider": "smartrecruiters", "slug": "acme", "id": "p1",
        "experience_level": "Entry-level"}
    assert "role_evidence_raw" not in jobs[0]


def test_smartrecruiters_detail_preserves_label_vs_numeric_jd_provenance(monkeypatch):
    label_only = {"jobAd": {"sections": {"jobDescription": {
        "text": "Build payment APIs for merchants."
    }}}}
    monkeypatch.setattr(ats, "_get_json", lambda *_a, **_k: label_only)
    update, status = ats.fetch_ats_detail({
        "provider": "smartrecruiters", "slug": "acme", "id": "p1",
        "experience_level": "Associate"})
    assert status == "complete"
    assert update["experience"] == "Entry-level"
    assert update["experience_source"] == "board_label"

    numeric = {"jobAd": {"sections": {"qualifications": {
        "text": "Candidates must have at least 2 years of backend experience."
    }}}}
    monkeypatch.setattr(ats, "_get_json", lambda *_a, **_k: numeric)
    update, status = ats.fetch_ats_detail({
        "provider": "smartrecruiters", "slug": "acme", "id": "p1",
        "experience_level": "Entry-level"})
    assert status == "complete"
    assert update["experience_source"] == "jd_numeric"
    assert update["experience"] == "2+ years"


def test_breezy_defers_missing_list_description_to_one_durable_detail(stub_http):
    stub_http({"breezy.hr": [{
        "_id": "p1", "name": "Backend Engineer",
        "location": {"city": "Pune", "country": {"name": "India"}},
        # Live list payloads normally omit this. Even if a tenant supplies a teaser it is not
        # trusted as duties; the public job page is the declared selective-detail source.
        "description": "UI Design UX Design",
        "published_date": "2026-09-20T10:00:00Z",
    }]})
    _name, jobs, _etag = ats.fetch_breezy("acme")
    assert jobs[0]["_detail_spec"] == {
        "provider": "breezy", "slug": "acme", "id": "p1"}
    assert "role_evidence_raw" not in jobs[0]


def test_breezy_detail_extracts_the_public_job_description(stub_http):
    stub_http({"__html__": (
        "<html><nav>Employer links</nav><div class='job-description'>"
        "<h2>Responsibilities</h2><ul><li>Build payment APIs.</li></ul>"
        "<h2>Qualifications</h2><p>Five years.</p></div></html>"
    )})
    update, status = ats.fetch_ats_detail(
        {"provider": "breezy", "slug": "acme", "id": "p1"})
    assert status == "complete"
    assert "Build payment APIs" in update["role_evidence_raw"]
    assert update["role_evidence_source"] == "breezy_public_job_page"


def test_inline_india_ats_sources_map_their_existing_description_fields(stub_http):
    stub_http({
        "__html__": "portal 12345678-1234-1234-1234-123456789abc here",
        "embedjobs": [{"id": "k1", "title": "Engineer",
                       "description": "Responsibilities: Build Keka APIs."}],
        "zohorecruit.com": {"data": [{
            "id": "z1", "Posting_Title": "Engineer", "Date_Opened": "03/19/2026",
            "Job_Description": "Responsibilities: Build Zoho APIs.",
        }]},
        "greythr.com": {"data": [{
            "id": "g1", "title": "Engineer",
            "description": "Responsibilities: Build greytHR APIs.",
        }]},
    })
    assert ats.fetch_keka("acme")[1][0]["role_evidence_raw"].endswith("Keka APIs.")
    assert ats.fetch_zoho("acme")[1][0]["role_evidence_raw"].endswith("Zoho APIs.")
    assert ats.fetch_greythr("acme")[1][0]["role_evidence_raw"].endswith("greytHR APIs.")


# --------------------------------------------------------------- pagination
class TestSmartRecruitersPagination:
    """limit=100 with no offset loop truncated 62 of 97 India boards (85% of postings)."""

    def _paged(self, total, page_size=100):
        def route(url):
            off = int(url.split("offset=")[1].split("&")[0])
            return {"totalFound": total, "offset": off,
                    "content": [{"id": f"p{off + i}", "name": "Engineer",
                                 "location": {"city": "Pune", "country": "in"}}
                                for i in range(min(page_size, max(0, total - off)))]}
        return route

    @pytest.fixture(autouse=True)
    def _no_detail_gets(self, monkeypatch):
        monkeypatch.setattr(ats, "smartrecruiters_exp", lambda *a, **k: "3+ years")
        from src.config import Config
        monkeypatch.setattr(Config, "ATS_SR_MAX_DETAIL_FETCHES", 0, raising=False)

    def test_fetches_past_the_first_page(self, monkeypatch):
        route = self._paged(250)
        monkeypatch.setattr(ats, "_get_text_with_etag",
                            lambda url, timeout=20, etag=None:
                            (route(url), None, "changed", None, None))
        monkeypatch.setattr(ats, "_get_json", lambda url, **k: route(url))
        _n, jobs, _e = ats.fetch_smartrecruiters("acme")
        assert len(jobs) == 250, "board was truncated"
        assert len({j["url"] for j in jobs}) == 250

    def test_stops_at_the_page_cap_and_warns(self, monkeypatch, caplog):
        route = self._paged(100_000)
        monkeypatch.setattr(ats, "_get_text_with_etag",
                            lambda url, timeout=20, etag=None:
                            (route(url), None, "changed", None, None))
        monkeypatch.setattr(ats, "_get_json", lambda url, **k: route(url))
        from src.config import Config
        monkeypatch.setattr(Config, "ATS_MAX_PAGES_PER_BOARD", 3, raising=False)
        _n, jobs, _e = ats.fetch_smartrecruiters("acme")
        assert len(jobs) == 300, "cap not honoured -- one board could dominate a run"
        assert any("page cap" in r.message for r in caplog.records), "cap must not be silent"

    def test_terminates_without_totalfound(self, monkeypatch):
        # totalFound absent must NOT stop after page 1 and must NOT loop forever
        def route(url):
            off = int(url.split("offset=")[1].split("&")[0])
            n = min(100, max(0, 150 - off))
            return {"offset": off, "content": [{"id": f"p{off + i}", "name": "Engineer",
                                                "location": {"city": "Pune"}} for i in range(n)]}
        monkeypatch.setattr(ats, "_get_text_with_etag",
                            lambda url, timeout=20, etag=None:
                            (route(url), None, "changed", None, None))
        monkeypatch.setattr(ats, "_get_json", lambda url, **k: route(url))
        _n, jobs, _e = ats.fetch_smartrecruiters("acme")
        assert len(jobs) == 150

    def test_304_still_short_circuits(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_text_with_etag",
                            lambda url, timeout=20, etag=None:
                            (None, "etag-1", "not_modified", None, None))
        result = ats.fetch_smartrecruiters("acme", etag="etag-1")
        name, jobs, etag = result
        assert jobs == [] and etag == "etag-1"
        assert result.outcome == "not_modified"

    def test_later_page_failure_preserves_rows_but_marks_partial(self, monkeypatch):
        first = self._paged(250)

        def route(url, timeout=20, etag=None):
            offset = int(url.split("offset=")[1].split("&")[0])
            if offset:
                return None, None, "failed", "rate_limited", None
            return first(url), None, "changed", None, None

        monkeypatch.setattr(ats, "_get_text_with_etag", route)
        result = ats.fetch_smartrecruiters("acme")
        assert len(result.jobs) == 100
        assert result.outcome == "partial" and result.failure_kind == "rate_limited"


def test_lever_later_page_failure_preserves_first_page_as_partial(monkeypatch):
    first = [{"id": str(i), "text": "Engineer", "hostedUrl": f"https://x/{i}"}
             for i in range(250)]

    def route(url, timeout=20, etag=None):
        if "skip=0" in url:
            return first, None, "changed", None, None
        return None, None, "failed", "transient", None

    monkeypatch.setattr(ats, "_get_text_with_etag", route)
    result = ats.fetch_lever("acme")
    assert len(result.jobs) == 250
    assert result.outcome == "partial" and result.failure_kind == "transient"


def test_lever_retries_same_cursor_with_smaller_page_when_body_cap_hits(monkeypatch):
    calls = []

    def route(url, timeout=20, etag=None):
        calls.append(url)
        limit = int(url.split("limit=")[1].split("&")[0])
        offset = int(url.split("skip=")[1])
        if limit == 250:
            return None, None, "failed", "response_too_large", None
        remaining = max(0, 260 - offset)
        rows = [{"id": str(offset + i), "text": "Engineer",
                 "hostedUrl": f"https://x/{offset + i}"}
                for i in range(min(limit, remaining))]
        return rows, None, "changed", None, None

    monkeypatch.setattr(ats, "_get_text_with_etag", route)
    result = ats.fetch_lever("acme")
    assert len(result.jobs) == 260
    assert len({job["id"] for job in result.jobs}) == 260
    assert result.metadata["page_size_fallbacks"] == 1
    assert "limit=250&skip=0" in calls[0] and "limit=125&skip=0" in calls[1]


def test_lever_discards_foreign_rows_before_retaining_description_objects(monkeypatch):
    payload = [
        {"id": "in", "text": "Engineer", "hostedUrl": "https://x/in",
         "categories": {"location": "Pune, India"}, "descriptionPlain": "India duties"},
        {"id": "us", "text": "Engineer", "hostedUrl": "https://x/us",
         "categories": {"location": "Austin, United States"},
         "descriptionPlain": "Foreign duties"},
    ]
    monkeypatch.setattr(ats, "_get_text_with_etag",
                        lambda *a, **k: (payload, None, "changed", None, None))
    result = ats.fetch_lever("acme", retain=lambda job: "India" in job["location"])
    assert [job["id"] for job in result.jobs] == ["in"]
    assert result.metadata["visited_rows"] == 2


class TestZappyhirePagination:
    NOW = datetime.fromtimestamp(1_750_000_000, tz=timezone.utc) + timedelta(hours=1)
    def _hits(self, ids):
        return {"results": {"hits": [{"_source": {"title": "Engineer", "job": i},
                                      "sort": [1_750_000_000_000]} for i in ids]}}

    def test_pages_past_fifty(self, monkeypatch):
        def route(url, **k):
            page = int(url.split("page=")[1].split("&")[0])
            start = (page - 1) * 50
            ids = list(range(start, min(start + 50, 120)))
            return self._hits(ids) if ids else {"results": {"hits": []}}
        monkeypatch.setattr(ats, "_get_json", route)
        _n, jobs, _e = ats.fetch_zappyhire("acme", now=self.NOW)
        assert len(jobs) == 120, "hard-capped at the first page"
        assert len({j["url"] for j in jobs}) == 120

    def test_stops_when_api_ignores_page_param(self, monkeypatch):
        # A backend that replays page 1 forever must not spin to the page cap.
        monkeypatch.setattr(ats, "_get_json", lambda url, **k: self._hits(range(50)))
        _n, jobs, _e = ats.fetch_zappyhire("acme", now=self.NOW)
        assert len(jobs) == 50, "duplicate ids should have terminated the loop"

    def test_short_page_ends_the_loop(self, monkeypatch):
        seen = []

        def route(url, **k):
            seen.append(url)
            return self._hits(range(10))
        monkeypatch.setattr(ats, "_get_json", route)
        _n, jobs, _e = ats.fetch_zappyhire("acme", now=self.NOW)
        assert len(jobs) == 10 and len(seen) == 1

    def test_dead_board_still_returns_none(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_json", lambda url, **k: None)
        assert ats.fetch_zappyhire("acme") is None


# --------------------------------------------------------------- date contract
class TestNeverFakesNow:
    """Guardrail #4: published is a real datetime or None -- never now()."""

    def test_ashby_reads_publishedat(self, stub_http):
        stub_http({"ashbyhq.com": {"jobs": [
            {"title": "Engineer", "jobUrl": "https://x/1",
             "descriptionPlain": "Responsibilities: Build APIs.",
             "publishedAt": "2026-07-01T00:00:00Z"}]}})
        _n, jobs, _e = ats.fetch_ashby("acme")
        assert jobs[0]["published"] == datetime(2026, 7, 1, tzinfo=timezone.utc)
        assert jobs[0]["role_evidence_raw"] == "Responsibilities: Build APIs."
        assert jobs[0]["role_evidence_source"] == "ashby_description"

    def test_lever_includes_duties_from_list_sections(self, stub_http):
        stub_http({"lever.co": [{
            "text": "Backend Engineer",
            "hostedUrl": "https://jobs.lever.co/acme/1",
            "createdAt": 1788211200000,
            "descriptionPlain": "Join our engineering team.",
            "lists": [
                {"text": "What you'll do", "content": "<ul><li>Build payment APIs.</li></ul>"},
                {"text": "Qualifications", "content": "<ul><li>Five years experience.</li></ul>"},
            ],
        }]})
        _n, jobs, _e = ats.fetch_lever("acme")
        assert "What you'll do" in jobs[0]["role_evidence_raw"]
        assert "Build payment APIs" in jobs[0]["role_evidence_raw"]

    def test_missing_date_is_none_not_now(self, stub_http):
        stub_http({"ashbyhq.com": {"jobs": [{"title": "Engineer", "jobUrl": "https://x/1"}]}})
        _n, jobs, _e = ats.fetch_ashby("acme")
        assert jobs[0]["published"] is None


class TestZappyhireNullSortSentinel:
    """The backend is Elasticsearch, which emits Long.MIN_VALUE for a document with NO
    value for the sort field (73 of 810 postings on one live board). That means "no date",
    not "epoch -292 million years"."""

    def _hits(self, sorts):
        return {"results": {"hits": [{"_source": {"title": "Engineer", "job": i},
                                      "sort": s} for i, s in enumerate(sorts)]}}

    NOW = datetime.fromtimestamp(1_750_000_000, tz=timezone.utc) + timedelta(hours=1)

    def test_min_value_sentinel_stops_the_useful_window_without_inventing_a_job(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_json",
                            lambda *a, **k: self._hits([[-9223372036854775808]]))
        result = ats.fetch_zappyhire("acme", now=self.NOW)
        assert result.jobs == []
        assert result.metadata["stop_reason"] == "null_tail"

    def test_real_millis_still_parse(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_json", lambda *a, **k: self._hits([[1_750_000_000_000]]))
        _n, jobs, _e = ats.fetch_zappyhire("acme", now=self.NOW)
        assert jobs[0]["published"] is not None
        assert jobs[0]["published"].year == 2025

    def test_seconds_valued_epoch_is_normalized_not_1970(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_json", lambda *a, **k: self._hits([[1_750_000_000]]))
        _n, jobs, _e = ats.fetch_zappyhire("acme", now=self.NOW)
        assert jobs[0]["published"].year == 2025, "blind /1000 would have given 1970"

    def test_missing_sort_stops_the_useful_window(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_json", lambda *a, **k: self._hits([[]]))
        result = ats.fetch_zappyhire("acme", now=self.NOW)
        assert result.jobs == [] and result.metadata["stop_reason"] == "null_tail"

    def test_mixed_board_keeps_the_datable_ones(self, monkeypatch):
        monkeypatch.setattr(ats, "_get_json", lambda *a, **k: self._hits(
            [[1_750_000_000_000], [-9223372036854775808], [1_760_000_000_000]]))
        result = ats.fetch_zappyhire("acme", now=self.NOW)
        assert len(result.jobs) == 2
        assert result.outcome == "partial"
        assert result.metadata["frontier_complete"] is False


# --------------------------------------------------------------- listing archive hook
class TestEveryFetchedRowIsArchived:
    """ARCHIVE_ENABLED: each fetcher hands EVERY row of a response to the listing archive at
    the point where the response is parsed -- before the India gate, the age cutoff, the replay
    guard and the detail queue. The vendor's item is stored unchanged."""

    def test_greenhouse_rows_and_their_board(self, stub_http, archive_spool):
        rows = [{"id": 1, "title": "Backend Engineer", "location": {"name": "Bengaluru"},
                 "absolute_url": "https://x/1", "updated_at": "2026-09-20T00:00:00Z"},
                {"id": 2, "title": "Sales Lead", "location": {"name": "London"},
                 "absolute_url": "https://x/2", "updated_at": "2020-01-01T00:00:00Z"}]
        stub_http({"greenhouse.io": {"jobs": rows, "name": "Acme"}})
        ats.fetch_greenhouse("acme")
        ats.fetch_greenhouse("acme")                              # the next poll: nothing new
        stored = archive_spool.rows()
        assert [row["item"] for row in stored] == rows
        assert {(row["source"], row["board"], row["kind"]) for row in stored} == {
            ("greenhouse.io", "gh:acme", "list")}

    def test_lever_rows_the_india_gate_drops(self, stub_http, archive_spool):
        payload = [
            {"id": "in", "text": "Engineer", "hostedUrl": "https://x/in",
             "categories": {"location": "Pune, India"}, "descriptionPlain": "India duties"},
            {"id": "us", "text": "Engineer", "hostedUrl": "https://x/us",
             "categories": {"location": "Austin, United States"},
             "descriptionPlain": "Foreign duties"}]
        stub_http({"lever.co": payload})
        result = ats.fetch_lever("acme", retain=lambda job: "India" in job["location"])
        assert [job["id"] for job in result.jobs] == ["in"]
        assert archive_spool.items() == payload

    def test_ashby_rows_the_stream_filter_drops(self, monkeypatch, archive_spool):
        payload = [
            {"id": "in", "title": "Engineer", "location": "Pune, India", "jobUrl": "https://x/in",
             "descriptionPlain": "India duties"},
            {"id": "de", "title": "Designer", "location": "Berlin, Germany",
             "jobUrl": "https://x/de", "descriptionPlain": "Foreign duties"}]

        def stream(url, array_key, *, etag=None, item_handler=None, **_kwargs):
            kept = [row for row in map(item_handler, payload) if row is not None]
            return kept, None, "changed", None, None

        monkeypatch.setattr(ats, "_stream_json_array_with_etag", stream)
        _name, jobs, _etag = ats.fetch_ashby("acme", retain=lambda job: "India" in job["location"])
        assert [job["title"] for job in jobs] == ["Engineer"]
        assert archive_spool.items() == payload
        assert archive_spool.rows()[0]["board"] == "as:acme"

    def test_ashby_rows_read_before_the_stream_broke_are_kept(self, monkeypatch, archive_spool):
        def stream(url, array_key, *, etag=None, item_handler=None, **_kwargs):
            item_handler({"id": "1", "title": "Engineer", "descriptionPlain": "Duties"})
            raise ConnectionError("reset by peer")

        monkeypatch.setattr(ats, "_stream_json_array_with_etag", stream)
        with pytest.raises(ConnectionError):
            ats.fetch_ashby("acme")
        assert [item["id"] for item in archive_spool.items()] == ["1"]

    def test_zappyhire_rows_older_than_the_window(self, stub_http, archive_spool):
        old = 1_600_000_000_000                                   # 2020: far outside any window
        hits = [{"_source": {"title": f"Engineer {n}", "job": n}, "sort": [old]}
                for n in range(3)]
        stub_http({"zappyhire": {"results": {"hits": hits}}})
        _name, jobs, _etag = ats.fetch_zappyhire(
            "acme", now=datetime(2026, 9, 30, tzinfo=timezone.utc))
        assert jobs == []
        assert archive_spool.items() == hits

    @pytest.mark.parametrize("fetch,routes,source", [
        ("fetch_smartrecruiters",
         {"smartrecruiters.com": {"content": [
             {"id": "p1", "name": "Engineer", "location": {"city": "Pune", "country": "in"},
              "releasedDate": "2026-09-20"}], "totalFound": 1}}, "smartrecruiters.com"),
        ("fetch_workable",
         {"workable.com": {"name": "Acme", "jobs": [
             {"shortcode": "W1", "title": "Engineer", "city": "Pune", "country": "India"}]}},
         "workable.com"),
        ("fetch_breezy",
         {"breezy.hr": [{"_id": "b1", "name": "Engineer",
                         "location": {"city": "Pune", "country": {"name": "India"}}}]},
         "breezy.hr"),
        ("fetch_keka",
         {"__html__": "portal 12345678-1234-1234-1234-123456789abc here",
          "embedjobs": [{"id": "k1", "title": "Engineer", "description": "Build Keka APIs."}]},
         "keka.com"),
        ("fetch_zoho",
         {"zohorecruit.com": {"data": [
             {"id": "z1", "Posting_Title": "Engineer", "City": "Pune",
              "Date_Opened": "01/07/2026", "Job_Description": "Build Zoho APIs."}]}},
         "zohorecruit.com"),
        ("fetch_greythr",
         {"greythr.com": {"data": [
             {"id": "g1", "title": "Engineer", "description": "Build greytHR APIs."}]}},
         "greythr.com"),
    ])
    def test_every_other_vendor_archives_its_rows(self, stub_http, archive_spool, fetch,
                                                  routes, source):
        stub_http(routes)
        assert getattr(ats, fetch)("acme") is not None
        vendor_rows = next(value for key, value in routes.items() if key != "__html__")
        if isinstance(vendor_rows, dict):
            vendor_rows = next(value for value in vendor_rows.values() if isinstance(value, list))
        stored = archive_spool.rows()
        assert [row["item"] for row in stored] == vendor_rows
        assert stored[0]["source"] == source and stored[0]["kind"] == "list"

    def test_a_detail_page_is_archived_as_a_second_fuller_record(self, stub_http,
                                                                 archive_spool):
        detail = {"id": "p1", "name": "Engineer", "location": {"city": "Pune", "country": "in"},
                  "jobAd": {"sections": {"jobDescription": {
                      "text": "Responsibilities: Build payment APIs."}}}}
        stub_http({"smartrecruiters.com": detail})
        update, status = ats.fetch_ats_detail({
            "provider": "smartrecruiters", "slug": "acme", "id": "p1",
            "experience_level": "Associate"})
        assert status == "complete"
        stored = archive_spool.rows()
        assert len(stored) == 1 and stored[0]["kind"] == "detail"
        assert stored[0]["item"] == detail and stored[0]["board"] == "sr:acme"

    def test_an_archive_failure_never_costs_the_fetch(self, stub_http, archive_spool, mocker):
        """Guardrail 2: fail-open. The archive is extra; the feed's own rows must still come."""
        mocker.patch("src.archive._store", side_effect=RuntimeError("archive is broken"))
        mocker.patch("src.archive.content_hash", side_effect=RuntimeError("archive is broken"))
        stub_http({"lever.co": [{"id": "1", "text": "Engineer", "hostedUrl": "https://x/1"}]})
        assert len(ats.fetch_lever("acme").jobs) == 1

    def test_the_archive_switched_off_costs_nothing(self, stub_http, mocker, tmp_path):
        store = mocker.patch("src.archive._store")
        stub_http({"lever.co": [{"id": "1", "text": "Engineer", "hostedUrl": "https://x/1"}]})
        assert len(ats.fetch_lever("acme").jobs) == 1
        store.assert_not_called()
