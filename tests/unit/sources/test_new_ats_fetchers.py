"""Unit coverage for the iCIMS / Trakstar / SuccessFactors fetchers (added 2026-08-29).

These three arrived together and share one property that makes them worth pinning hard: NONE
of them puts a posting date on its listing. iCIMS and SuccessFactors keep it on the job page
(so the fetcher is two-step and the date depends on a budget being spent), and Trakstar does
not publish one anywhere. That makes the date the thing most likely to silently regress here,
in exactly the way the Ashby `publishedAt` bug did -- ingested fine, never deliverable, no
error anywhere.

Every test drives a stubbed HTTP layer; no network is touched.
"""
import pytest
from datetime import datetime, timezone

from src.sources import ats


# --------------------------------------------------------------- helpers
@pytest.fixture
def stub_net(monkeypatch):
    """Route the module's two text fetchers at {url_substring: body}."""
    calls = []

    def make(routes):
        def _pick(url):
            calls.append(url)
            for frag, payload in routes.items():
                if frag in url:
                    # A callable route is handed the URL, so a test can vary the body by
                    # page without reaching around the fixture (and around its sleep patch).
                    return payload(url) if callable(payload) else payload
            return None

        monkeypatch.setattr(ats, "_cffi_text",
                            lambda url, timeout=25, profile="chrome124": _pick(url))
        monkeypatch.setattr(ats, "_get_text_ua", lambda url, timeout=20, ua=None: _pick(url))
        # The two-step fetchers sleep between detail GETs; nothing here needs real time.
        monkeypatch.setattr(ats.time, "sleep", lambda *_a, **_k: None)
        return calls

    return make


def _icims_card(jid, title, loc):
    return (f'<li class="iCIMS_JobCardItem"><div class="row">'
            f'<div class="col-xs-6 header left"><span class="sr-only field-label">Job Locations'
            f'</span><span > {loc}</span></div>'
            f'<div class="col-xs-12 title">'
            f'<a href="https://acme.icims.com/jobs/{jid}/{title.lower()}/job?in_iframe=1" '
            f'class="iCIMS_Anchor" title="{jid} - {title}"><h3 > {title}</h3></a></div>'
            f'</div></li>')


def _icims_listing(cards):
    return '<ul class="container-fluid iCIMS_JobsTable">' + "".join(cards) + "</ul>"


def _icims_detail(date_posted="2026-08-20T10:00:00.000Z", desc="We want 4 years of experience."):
    import json
    body = {"@type": "JobPosting", "datePosted": date_posted, "description": desc,
            "jobLocation": [{"@type": "Place", "address": {
                "@type": "PostalAddress", "addressLocality": "Bengaluru",
                "addressRegion": "KA", "addressCountry": "IN"}}]}
    return ('<html><script type="application/ld+json">' + json.dumps(body) +
            "</script></html>")


# --------------------------------------------------------------- iCIMS
class TestIcims:
    def test_reads_title_location_and_url_from_the_card(self, stub_net):
        stub_net({"/jobs/search": _icims_listing([_icims_card(11, "Engineer", "IN-KA-Bengaluru")]),
                  "/jobs/11/": _icims_detail()})
        name, jobs, _ = ats.fetch_icims("acme")
        assert len(jobs) == 1
        assert jobs[0]["title"] == "Engineer"
        assert jobs[0]["url"] == "https://acme.icims.com/jobs/11/engineer/job?in_iframe=1"

    def test_date_comes_from_the_detail_json_ld(self, stub_net):
        stub_net({"/jobs/search": _icims_listing([_icims_card(11, "Engineer", "IN-KA-Bengaluru")]),
                  "/jobs/11/": _icims_detail("2026-08-20T10:00:00.000Z")})
        _n, jobs, _e = ats.fetch_icims("acme")
        assert jobs[0]["published"] == datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)

    def test_detail_is_not_spent_on_a_non_india_posting(self, stub_net):
        """The N+1 rule. A US card must cost ZERO detail GETs -- that is the whole reason the
        India+tech gate is applied inside the fetcher rather than left to the adapter."""
        calls = stub_net({"/jobs/search": _icims_listing([_icims_card(11, "Engineer", "US-OH-Dayton")]),
                          "/jobs/11/": _icims_detail()})
        _n, jobs, _e = ats.fetch_icims("acme")
        assert jobs[0]["published"] is None
        assert not [c for c in calls if "/jobs/11/" in c]

    def test_detail_is_not_spent_on_a_non_tech_posting(self, stub_net):
        calls = stub_net({"/jobs/search": _icims_listing(
            [_icims_card(11, "Dental Hygienist", "IN-KA-Bengaluru")]), "/jobs/11/": _icims_detail()})
        ats.fetch_icims("acme")
        assert not [c for c in calls if "/jobs/11/" in c]

    def test_missing_date_is_none_never_now(self, stub_net):
        stub_net({"/jobs/search": _icims_listing([_icims_card(11, "Engineer", "IN-KA-Bengaluru")]),
                  "/jobs/11/": _icims_detail(date_posted=None)})
        _n, jobs, _e = ats.fetch_icims("acme")
        assert jobs[0]["published"] is None

    def test_unreadable_first_page_is_a_health_failure(self, stub_net):
        """None means "this board is unhealthy" and drives the failure backoff. An alive board
        with no openings must NOT take that path."""
        stub_net({})
        assert ats.fetch_icims("acme") is None

    def test_empty_board_is_alive_not_dead(self, stub_net):
        stub_net({"/jobs/search": _icims_listing([])})
        res = ats.fetch_icims("acme")
        assert res is not None and res[1] == []

    def test_pages_until_a_page_repeats(self, stub_net):
        """A site that ignores `pr` and replays page 1 must stop the loop, not spin to the cap."""
        page = _icims_listing([_icims_card(11, "Engineer", "IN-KA-Bengaluru")])
        calls = stub_net({"/jobs/search": page, "/jobs/11/": _icims_detail()})
        _n, jobs, _e = ats.fetch_icims("acme")
        assert len(jobs) == 1
        assert len([c for c in calls if "/jobs/search" in c]) == 2   # page 0, then the repeat

    def test_missing_curl_cffi_is_shouted_about_not_folded_into_a_board_verdict(
            self, monkeypatch, caplog):
        """A missing wheel would otherwise return None for every board, collect a consecutive
        failure per poll, and DEACTIVATE the whole platform on the 8th — silently."""
        import logging
        from src.sources import ats as m
        monkeypatch.setattr(m, "_cffi_missing_logged", False)

        def _boom(*_a, **_k):
            raise ImportError("No module named 'curl_cffi'")

        monkeypatch.setattr(m, "_cffi_session", _boom)
        with caplog.at_level(logging.ERROR):
            assert m._cffi_text("https://acme.icims.com/jobs/search") is None
        assert any(getattr(r, "status", None) == "dependency_missing" for r in caplog.records)

    def test_budget_exhaustion_leaves_a_dated_row_undated_but_keeps_it(self, stub_net, monkeypatch):
        from src.config import Config
        monkeypatch.setattr(Config, "ATS_ICIMS_MAX_DETAIL_FETCHES", 1, raising=False)
        cards = [_icims_card(11, "Engineer", "IN-KA-Bengaluru"),
                 _icims_card(12, "Developer", "IN-KA-Bengaluru")]
        stub_net({"/jobs/search": _icims_listing(cards),
                  "/jobs/11/": _icims_detail(), "/jobs/12/": _icims_detail()})
        _n, jobs, _e = ats.fetch_icims("acme")
        assert len(jobs) == 2                       # nothing is dropped for lack of budget
        assert [bool(j["published"]) for j in jobs] == [True, False]


class TestIcimsLocation:
    """iCIMS locations are hyphen-delimited codes whose COUNTRY is positional. These pin the
    one case that must never regress: Indiana is not India."""

    def test_country_code_after_a_region_prefix_is_india(self):
        from src.pipeline.categorize import is_india
        assert is_india(ats._icims_location("APJ-IN-Remote"))
        assert is_india(ats._icims_location("APAC-IN-TG-Hyderabad"))

    def test_leading_country_code_is_india(self):
        from src.pipeline.categorize import is_india
        assert is_india(ats._icims_location("IN-KA-Bengaluru"))

    def test_indiana_is_not_india(self):
        """`US-IN-Indianapolis` has an `IN` segment and is Indiana. Reading the country
        positionally (first segment, after any super-region) is what keeps them apart —
        the airport-code bug family, which the gate must never be relaxed for."""
        from src.pipeline.categorize import is_india
        assert ats._icims_location("US-IN-Indianapolis") == "US-IN-Indianapolis"
        assert not is_india(ats._icims_location("US-IN-Indianapolis"))

    def test_other_countries_pass_through_untouched(self):
        assert ats._icims_location("MY-Kuala Lumpur-Kuala Lumpur") == "MY-Kuala Lumpur-Kuala Lumpur"
        assert ats._icims_location("") == ""

    def test_location_is_read_from_either_tenant_layout(self):
        """One live tenant puts the location in a header column, another in `additionalFields`
        behind a map-marker glyph. A layout-keyed regex found the first and returned "" for the
        second — and an empty location fails the India gate, so that whole board was dropped
        silently. The screen-reader label is the constant; match that, not the layout."""
        header_style = (
            '<div class="col-xs-6 header left">'
            '<span class="sr-only field-label">Job Locations</span>'
            '<span > IN-KA-Bengaluru</span></div>')
        tag_style = (
            '<dl class="iCIMS_JobHeaderGroup"><div class="iCIMS_JobHeaderTag">'
            '<dt class="iCIMS_JobHeaderField">'
            '<span class="glyphicons glyphicons-map-marker" aria-hidden="true"></span> '
            '<span class="sr-only field-label">Location</span></dt>'
            '<dd class="iCIMS_JobHeaderData"><span > APJ-IN-TG-Hyderabad</span></dd></div></dl>')

        for markup, expect in ((header_style, "IN-KA-Bengaluru"),
                               (tag_style, "APJ-IN-TG-Hyderabad")):
            m = ats._ICIMS_LOC.search(markup)
            assert m, f"no location found in {expect} layout"
            assert ats._strip_tags(m.group(1)) == expect

    def test_a_card_with_no_location_yields_empty_not_garbage(self):
        """Better an empty location (the row is dropped by the gate) than a wrong one."""
        assert ats._ICIMS_LOC.search('<div class="col-xs-12 title">no location here</div>') is None

class TestIcimsDetailAddress:
    def test_placeholder_parts_are_dropped_and_country_expanded(self, stub_net):
        """A live posting's address read Remote / UNAVAILABLE / IN. Joined naively that is
        "Remote, UNAVAILABLE, IN", which fails the India gate — so buying the date COST the
        job: dated, then dropped as non-India."""
        import json
        detail = ('<html><script type="application/ld+json">' + json.dumps({
            "@type": "JobPosting", "datePosted": "2026-07-27T00:00:00Z",
            "description": "Needs 5 years.",
            "jobLocation": [{"@type": "Place", "address": {
                "@type": "PostalAddress", "addressLocality": "Remote",
                "addressRegion": "UNAVAILABLE", "addressCountry": "IN"}}]}) + "</script></html>")
        stub_net({"/jobs/search": _icims_listing(
                      [_icims_card(11, "Engineer", "APJ-IN-Remote")]),
                  "/jobs/11/": detail})
        _n, jobs, _e = ats.fetch_icims("acme")
        from src.pipeline.categorize import is_india
        assert jobs[0]["location"] == "Remote, India"
        assert is_india(jobs[0]["location"])
        assert jobs[0]["published"] is not None

    def test_company_name_drops_the_subdomain_affix(self):
        assert ats._icims_company("careers-quest") == "quest"
        assert ats._icims_company("jobs-acme") == "acme"
        assert ats._icims_company("acme-careers") == "acme"
        assert ats._icims_company("acme") == "acme"


# --------------------------------------------------------------- Trakstar
def _tk_item(code, title, loc):
    return (f'<div class="js-card list-item list-item-clickable js-careers-page-job-list-item" '
            f'data-href="/jobs/{code}/"><a href="/jobs/{code}/">'
            f'<h3 class="rb-h3 js-job-list-opening-name cut-text" title="{title}">{title}</h3>'
            f'<div class="rb-text-6 js-job-list-opening-loc cut-text" title="{loc}">'
            f'<span class="meta-job-location-city">x</span></div></a></div>')


class TestTrakstar:
    def test_reads_openings_with_a_job_unique_url(self, stub_net):
        stub_net({"hire.trakstar.com": _tk_item("fk0igf", "Senior Software Developer",
                                                "Mumbai, Maharashtra, India ")})
        _n, jobs, _e = ats.fetch_trakstar("browserstack")
        assert len(jobs) == 1
        assert jobs[0]["url"] == "https://browserstack.hire.trakstar.com/jobs/fk0igf/"
        assert jobs[0]["location"] == "Mumbai, Maharashtra, India"

    def test_two_openings_do_not_collapse_to_one_url(self, stub_net):
        """job _id is md5(url); a board-unique fallback URL would collapse the whole company
        to a single posting. Two cards must yield two distinct URLs."""
        stub_net({"hire.trakstar.com": _tk_item("aaa", "Engineer", "Pune, India")
                                       + _tk_item("bbb", "Developer", "Pune, India")})
        _n, jobs, _e = ats.fetch_trakstar("acme")
        assert len({j["url"] for j in jobs}) == 2

    def test_date_is_none_because_the_platform_publishes_none(self, stub_net):
        """Pinned deliberately. If someone later "fixes" this by stamping now(), the freshness
        gate stops meaning anything and stale jobs get pushed as new."""
        stub_net({"hire.trakstar.com": _tk_item("aaa", "Engineer", "Pune, India")})
        _n, jobs, _e = ats.fetch_trakstar("acme")
        assert jobs[0]["published"] is None

    def test_pages_past_the_first_screen(self, stub_net):
        """REGRESSION. The careers page renders 25 openings and shows NO pagination control —
        no next link, no "load more" — so a single GET looks complete. One live tenant's own
        header read "43 Openings" while the page carried 25: a silent 42% loss."""
        pages = {1: "".join(_tk_item(f"a{i}", f"Engineer {i}", "Pune, India") for i in range(3)),
                 2: "".join(_tk_item(f"b{i}", f"Developer {i}", "Pune, India") for i in range(3)),
                 3: _tk_item("c0", "Analyst", "Pune, India")}   # short page -> the end

        calls = stub_net({"hire.trakstar.com":
                          lambda url: pages.get(int(url.split("&p=")[1]), "")})
        with_size = 3
        from src.config import Config
        old_size = Config.ATS_TRAKSTAR_PAGE_SIZE
        Config.ATS_TRAKSTAR_PAGE_SIZE = with_size
        try:
            _n, jobs, _e = ats.fetch_trakstar("acme")
        finally:
            Config.ATS_TRAKSTAR_PAGE_SIZE = old_size

        assert len(jobs) == 7, "every page's openings must land"
        pages_asked = sorted({int(u.split("&p=")[1]) for u in calls})
        assert pages_asked == [1, 2, 3]

    def test_a_replayed_page_stops_the_walk(self, stub_net):
        """A site that ignores `p` would otherwise be walked to the cap collecting duplicates."""
        calls = stub_net({"hire.trakstar.com": _tk_item("aaa", "Engineer", "Pune, India")})
        _n, jobs, _e = ats.fetch_trakstar("acme")
        assert len(jobs) == 1
        assert len(calls) == 1, "a short first page is already the end"

    def test_asks_for_a_large_page(self, stub_net):
        calls = stub_net({"hire.trakstar.com": _tk_item("aaa", "Engineer", "Pune, India")})
        ats.fetch_trakstar("acme")
        assert "limit=" in calls[0] and "&p=1" in calls[0]

    def test_dead_tenant_is_a_health_failure(self, stub_net):
        stub_net({})
        assert ats.fetch_trakstar("acme") is None

    def test_tenant_with_no_openings_is_alive(self, stub_net):
        stub_net({"hire.trakstar.com": "<html><body>Jobs at Acme</body></html>"})
        res = ats.fetch_trakstar("acme")
        assert res is not None and res[1] == []


# --------------------------------------------------------------- HireBridge
def _hb_page(groups, title="Acme Career Center"):
    """groups: [(location_html_class, location, [(jid, job_title)])]"""
    out = [f"<html><head><title>\n\t{title}\n</title></head><body>"]
    for cls, loc, jobs in groups:
        out.append(f'<span class="{cls}">{loc}</span>')
        for jid, jt in jobs:
            out.append('<ul class="jobs"><li><span class="job">'
                       f'<a id="x_hyper" href="/v3/Jobs/JobDetails.aspx?cid=7844&amp;jid={jid}'
                       f'&amp;locvalue=1225&amp;bid=8">{jt}</a></span>'
                       '<span class="department"> Sales </span></li></ul>')
    out.append("</body></html>")
    return "".join(out)


class TestHireBridge:
    def _stub(self, stub_net, body):
        return stub_net({"list.aspx": body})

    def test_location_comes_from_the_group_header(self, stub_net):
        """The page emits a location header then the jobs under it. A parser that reads each
        <li> in isolation gets a title and NO location — and an empty location fails the India
        gate, dropping the whole board silently. That is the iCIMS bug, in a new place."""
        self._stub(stub_net, _hb_page([
            ("groupbyname-simple", "Mumbai", [(1, "Backend Engineer")]),
            ("groupbyname-simple", "Austin, TX", [(2, "Sales Lead")])]))
        _n, jobs, _e = ats.fetch_hirebridge("7844")
        by_title = {j["title"]: j["location"] for j in jobs}
        assert by_title["Backend Engineer"] == "Mumbai"
        assert by_title["Sales Lead"] == "Austin, TX"

    def test_both_tenant_header_classes_are_matched(self, stub_net):
        """One live tenant uses `groupbyname-simple`, another `groupbyname`. Matching the exact
        class would silently lose every location on one of them."""
        self._stub(stub_net, _hb_page([
            ("groupbyname", "Pune, India", [(1, "QA Engineer")]),
            ("groupbyname-simple", "Bengaluru", [(2, "Data Engineer")])]))
        _n, jobs, _e = ats.fetch_hirebridge("7844")
        assert {j["location"] for j in jobs} == {"Pune, India", "Bengaluru"}

    def test_escaped_hrefs_still_yield_the_job_id(self, stub_net):
        """The page writes `&amp;jid=611118`, so the separator before `jid` is `;` not `&`.
        Reading parameters without unescaping returned zero jobs from a full board."""
        self._stub(stub_net, _hb_page([("groupbyname", "Mumbai", [(611118, "Engineer")])]))
        _n, jobs, _e = ats.fetch_hirebridge("7844")
        assert len(jobs) == 1
        assert jobs[0]["url"].endswith("JobDetails.aspx?cid=7844&jid=611118")

    def test_url_is_canonical_and_job_unique(self, stub_net):
        """job _id is md5(url). The page's own links carry locvalue/bid navigation noise that
        would change the hash; cid+jid alone renders the same page."""
        self._stub(stub_net, _hb_page([("groupbyname", "Mumbai",
                                        [(1, "Engineer"), (2, "Developer")])]))
        _n, jobs, _e = ats.fetch_hirebridge("7844")
        assert len({j["url"] for j in jobs}) == 2
        assert all("locvalue" not in j["url"] and "bid=" not in j["url"] for j in jobs)

    def test_a_job_is_not_counted_twice(self, stub_net):
        page = _hb_page([("groupbyname", "Mumbai", [(1, "Engineer")]),
                         ("groupbyname", "Mumbai", [(1, "Engineer")])])
        self._stub(stub_net, page)
        _n, jobs, _e = ats.fetch_hirebridge("7844")
        assert len(jobs) == 1

    def test_date_is_none_because_the_platform_publishes_none(self, stub_net):
        """Checked both surfaces for ISO, US-style, month-name and relative dates, date meta
        tags and JSON-LD: nothing anywhere. Pinned so nobody "fixes" it with now()."""
        self._stub(stub_net, _hb_page([("groupbyname", "Mumbai", [(1, "Engineer")])]))
        _n, jobs, _e = ats.fetch_hirebridge("7844")
        assert jobs[0]["published"] is None

    def test_unknown_cid_is_a_health_failure_not_an_empty_board(self, stub_net):
        """HireBridge answers 200 with an "ATS Error" page for a cid that does not exist, so
        the status alone would record a phantom board as alive-but-empty forever."""
        self._stub(stub_net, "<html><head><title>Hirebridge ATS Error</title></head></html>")
        assert ats.fetch_hirebridge("6000") is None

    def test_unreachable_board_is_a_health_failure(self, stub_net):
        stub_net({})
        assert ats.fetch_hirebridge("7844") is None

    def test_live_tenant_with_no_openings_is_alive(self, stub_net):
        self._stub(stub_net, _hb_page([], title="Acme Career Center"))
        res = ats.fetch_hirebridge("7844")
        assert res is not None and res[1] == []

    def test_company_name_drops_the_career_center_suffix(self):
        assert ats._hb_company("Numerator Career Center") == "Numerator"
        assert ats._hb_company("Menard, Inc Career Center") == "Menard, Inc"
        assert ats._hb_company("Acme Careers") == "Acme"


# --------------------------------------------------------------- Taleo
def _tl_body(rows, total=None, page=1):
    return {"requisitionList": rows,
            "pagingData": {"currentPageNo": page, "pageSize": 25,
                           "totalCount": total if total is not None else len(rows)}}


def _tl_row(jid, title="Backend Engineer", locs='["Bengaluru"]', date="Sep 4, 2026",
            linked=0, loccols=(1,), extra=None):
    col = [title, locs, date]
    if extra:
        col = extra
    return {"jobId": str(jid), "contestNo": "1", "column": col,
            "linkedColumn": linked, "locationsColumns": list(loccols)}


@pytest.fixture
def stub_taleo(monkeypatch):
    """Stub the career-section resolve and the jobs POST."""
    def make(pages, company="Acme Career Section", cs="2", portal="101430233"):
        monkeypatch.setattr(ats, "_tl_resolve", lambda z, timeout=25: (cs, portal, company))
        calls = []

        def _post(zone, prt, page, timeout=25):
            calls.append(page)
            return pages(page) if callable(pages) else pages.get(page)

        monkeypatch.setattr(ats, "_tl_post", _post)
        return calls
    return make


class TestTaleo:
    def test_reads_title_location_and_date(self, stub_taleo):
        stub_taleo({1: _tl_body([_tl_row(494946)])})
        name, jobs, _ = ats.fetch_taleo("cu")
        assert name == "Acme"
        assert jobs[0]["title"] == "Backend Engineer"
        assert jobs[0]["location"] == "Bengaluru"
        assert jobs[0]["published"] == datetime(2026, 9, 4, tzinfo=timezone.utc)
        assert jobs[0]["url"].endswith("/careersection/2/jobdetail.ftl?job=494946")

    def test_columns_are_read_by_name_not_position(self, stub_taleo):
        """`column` is the career section's CONFIGURED column list, so its order is someone's
        configuration. Taleo names the title and location indices; only one zone was reachable
        to develop against, and a positional guess from one tenant is what cost a bug on
        SuccessFactors, iCIMS and HireBridge."""
        row = _tl_row(1, linked=2, loccols=(0,),
                      extra=['["Pune"]', "Sep 4, 2026", "Data Engineer"])
        stub_taleo({1: _tl_body([row])})
        _n, jobs, _e = ats.fetch_taleo("cu")
        assert jobs[0]["title"] == "Data Engineer"
        assert jobs[0]["location"] == "Pune"
        assert jobs[0]["published"] == datetime(2026, 9, 4, tzinfo=timezone.utc)

    def test_the_date_is_found_not_indexed(self, stub_taleo):
        """Taleo does not name the date column, so it is located by parsing — a section that
        adds a column before it must not shift the date out from under the reader."""
        row = _tl_row(1, linked=0, loccols=(1,),
                      extra=["Engineer", '["Mumbai"]', "Full Time", "Sep 4, 2026"])
        stub_taleo({1: _tl_body([row])})
        _n, jobs, _e = ats.fetch_taleo("cu")
        assert jobs[0]["published"] == datetime(2026, 9, 4, tzinfo=timezone.utc)

    def test_a_dateless_section_yields_none_never_now(self, stub_taleo):
        row = _tl_row(1, linked=0, loccols=(1,), extra=["Engineer", '["Mumbai"]', "Full Time"])
        stub_taleo({1: _tl_body([row])})
        _n, jobs, _e = ats.fetch_taleo("cu")
        assert jobs[0]["published"] is None

    def test_multiple_location_columns_are_joined(self, stub_taleo):
        row = _tl_row(1, loccols=(1,), extra=["Eng", '["Pune","Mumbai"]', "Sep 4, 2026"])
        stub_taleo({1: _tl_body([row])})
        _n, jobs, _e = ats.fetch_taleo("cu")
        assert jobs[0]["location"] == "Pune, Mumbai"

    def test_pages_until_the_declared_total(self, stub_taleo):
        pages = {1: _tl_body([_tl_row(i) for i in range(25)], total=30, page=1),
                 2: _tl_body([_tl_row(100 + i) for i in range(5)], total=30, page=2)}
        calls = stub_taleo(pages)
        _n, jobs, _e = ats.fetch_taleo("cu")
        assert len(jobs) == 30
        assert calls == [1, 2]

    def test_a_replayed_page_stops_the_walk(self, stub_taleo):
        calls = stub_taleo(lambda page: _tl_body([_tl_row(1)], total=999, page=page))
        _n, jobs, _e = ats.fetch_taleo("cu")
        assert len(jobs) == 1
        assert calls == [1, 2]

    def test_unresolvable_zone_is_a_health_failure(self, monkeypatch):
        monkeypatch.setattr(ats, "_tl_resolve", lambda z, timeout=25: (None, None, ""))
        assert ats.fetch_taleo("zzz") is None

    def test_unreachable_first_page_is_a_health_failure(self, stub_taleo):
        stub_taleo({})
        assert ats.fetch_taleo("cu") is None

    def test_a_zone_with_no_postings_is_alive(self, stub_taleo):
        stub_taleo({1: _tl_body([], total=0)})
        res = ats.fetch_taleo("cu")
        assert res is not None and res[1] == []

    def test_company_suffix_is_stripped(self):
        assert ats._tl_company("University of Colorado Career Section") == "University of Colorado"
        assert ats._tl_company("Acme - Careers") == "Acme"


class TestCffiProfiles:
    def test_the_two_platforms_do_not_share_a_profile(self):
        """Measured, not preference: chrome124 is the ONE profile HireBridge refuses, and the
        one iCIMS requires. Collapsing these into a shared default breaks one of them."""
        assert ats.CFFI_PROFILE["icims"] == "chrome124"
        assert ats.CFFI_PROFILE["hirebridge"] != "chrome124"

    def test_sessions_are_cached_per_profile(self, monkeypatch):
        made = []

        class _FakeReq:
            @staticmethod
            def Session(impersonate=None):
                made.append(impersonate)
                return object()

        import sys, types
        mod = types.ModuleType("curl_cffi")
        mod.requests = _FakeReq
        monkeypatch.setitem(sys.modules, "curl_cffi", mod)
        monkeypatch.setattr(ats._local, "cffi", None, raising=False)

        a1 = ats._cffi_session("chrome124")
        a2 = ats._cffi_session("chrome124")
        b1 = ats._cffi_session("chrome120")
        assert a1 is a2, "same profile reuses one session"
        assert b1 is not a1, "a different profile gets its own"
        assert made == ["chrome124", "chrome120"]


# --------------------------------------------------------------- SuccessFactors
def _sf_tiles(ids, title="Platform Engineer"):
    """A tile as CSB renders it: the <li> carries id + url, the anchor inside carries the title.
    Both are platform markup, present on every tenant -- the tile's other columns are theme
    configuration and are deliberately never parsed."""
    return "".join(
        f'<li class="job-tile job-id-{i} job-row-index-1" '
        f'data-url="/job/Bangalore-Engineer-560066/{i}/" data-row-index="1">'
        f'<a class="jobTitle-link fontcolorabc" href="/job/x/{i}/">{title}</a>' for i in ids)


def _sf_detail(date_posted="Fri Aug 28 02:00:00 UTC 2026", title="Senior Engineer"):
    return (f'<html><meta itemprop="title" content="{title}">'
            f'<meta itemprop="datePosted" content="{date_posted}">'
            f'<meta itemprop="addressLocality" content="Bangalore">'
            f'<meta itemprop="addressRegion" content="KA">'
            f'<meta itemprop="addressCountry" content="IN">'
            f'<meta itemprop="hiringOrganization" content="SAP">'
            f'<span itemprop="description">Requires 5 years of experience.</span></html>')


class TestSuccessFactors:
    def test_title_from_the_tile_date_and_location_from_the_detail(self, stub_net):
        stub_net({"tile-search-results": _sf_tiles([101], title="Senior Engineer"),
                  "/job/": _sf_detail()})
        name, jobs, _ = ats.fetch_successfactors("jobs.sap.com")
        assert name == "SAP"
        assert jobs[0]["title"] == "Senior Engineer"
        assert jobs[0]["location"] == "Bangalore, KA, IN"
        assert jobs[0]["published"] == datetime(2026, 8, 28, 2, 0, tzinfo=timezone.utc)

    def test_a_tenant_publishing_no_microdata_still_yields_rows(self, stub_net):
        """REGRESSION. Reading the title from the DETAIL page meant a tenant that publishes
        only `description` (measured live: one of the two tenants checked) yielded nothing at
        all. Title comes from the tile now, so such a tenant produces real, apply-able rows --
        dateless, so corpus-only, which is the honest outcome rather than silence."""
        bare = '<html><span itemprop="description">Needs 5 years.</span></html>'
        stub_net({"tile-search-results": _sf_tiles([101], title="DevOps Engineer"),
                  "/job/": bare})
        _n, jobs, _e = ats.fetch_successfactors("jobs.bayer.com")
        assert len(jobs) == 1
        assert jobs[0]["title"] == "DevOps Engineer"
        assert jobs[0]["published"] is None

    def test_fallback_company_is_not_the_word_jobs(self, stub_net):
        """`jobs.<company>.com` is most of the fleet; taking the first host label named every
        one of them "Jobs"."""
        bare = "<html>no microdata</html>"
        stub_net({"tile-search-results": _sf_tiles([101]), "/job/": bare})
        name, _jobs, _e = ats.fetch_successfactors("jobs.bayer.com")
        assert name == "Bayer"

    def test_microdata_is_read_as_attribute_OR_element_text(self, stub_net):
        """SuccessFactors publishes its microdata in BOTH shapes and which one a field uses is
        not guessable: `datePosted` is a `content="..."` attribute while `hiringOrganization`
        and `description` are the element's TEXT. An attribute-only reader silently loses
        whichever fields a tenant renders the other way."""
        detail = ('<html><meta itemprop="datePosted" content="Fri Aug 28 02:00:00 UTC 2026">'
                  '<span itemprop="hiringOrganization" class="x">Bayer AG\n   </span>'
                  '<span itemprop="description">Requires 5 years of experience.</span></html>')
        stub_net({"tile-search-results": _sf_tiles([101], title="Engineer"), "/job/": detail})
        name, jobs, _e = ats.fetch_successfactors("jobs.bayer.com")
        assert name == "Bayer AG"                                    # element text
        assert jobs[0]["published"] == datetime(2026, 8, 28, 2, 0, tzinfo=timezone.utc)  # attribute
        assert jobs[0]["experience"]                                 # element text

    def test_java_date_format_is_parsed_not_dropped(self):
        """SuccessFactors stamps Java's Date.toString(), which fromisoformat cannot read.
        Letting `_epoch_or_iso` return None for it would make every SF job undeliverable --
        the Ashby failure mode exactly."""
        assert ats._sf_date("Fri Aug 28 02:00:00 UTC 2026") == datetime(
            2026, 8, 28, 2, 0, tzinfo=timezone.utc)

    def test_iso_date_still_works(self):
        assert ats._sf_date("2026-08-28T02:00:00Z") == datetime(
            2026, 8, 28, 2, 0, tzinfo=timezone.utc)

    def test_unparseable_date_is_none_never_now(self):
        assert ats._sf_date("sometime last spring") is None
        assert ats._sf_date("") is None

    def test_asks_the_site_for_india_and_sorts_by_recency(self, stub_net):
        calls = stub_net({"tile-search-results": _sf_tiles([101]), "/job/": _sf_detail()})
        ats.fetch_successfactors("jobs.sap.com")
        listing = [c for c in calls if "tile-search-results" in c][0]
        assert "locationsearch=India" in listing
        assert "sortColumn=referencedate" in listing and "sortDirection=desc" in listing

    def test_paging_learns_this_tenants_page_size(self, stub_net):
        """SAP renders 25 tiles a page, Bayer 10, and `startrow` is a ROW offset. A hardcoded
        25 stopped the walk after Bayer's first 10 postings, silently -- so the size is learned
        from page 1 and the walk terminates on a replayed or short page instead."""
        pages = {0: _sf_tiles(range(101, 111)),      # a 10/page tenant, full first page
                 10: _sf_tiles(range(201, 211)),     # another full page -> keep going
                 20: _sf_tiles([301])}               # short page -> that was the end
        calls = stub_net({
            "tile-search-results": lambda url: pages.get(int(url.split("startrow=")[1]), ""),
            "/job/": _sf_detail(),
        })
        _n, jobs, _e = ats.fetch_successfactors("jobs.bayer.com")
        starts = sorted({int(u.split("startrow=")[1]) for u in calls
                         if "tile-search-results" in u})
        assert starts == [0, 10, 20], "startrow must advance by THIS tenant's page size"
        assert len(jobs) == 21

    def test_a_replayed_page_stops_the_walk(self, stub_net):
        """A site that ignores `startrow` would otherwise page to the cap collecting nothing."""
        calls = stub_net({"tile-search-results": _sf_tiles(range(101, 111)),
                          "/job/": _sf_detail()})
        _n, jobs, _e = ats.fetch_successfactors("jobs.sap.com")
        assert len(jobs) == 10
        assert len([u for u in calls if "tile-search-results" in u]) == 2

    def test_unreachable_site_is_a_health_failure(self, stub_net):
        stub_net({})
        assert ats.fetch_successfactors("jobs.sap.com") is None

    def test_site_with_no_postings_is_alive(self, stub_net):
        stub_net({"tile-search-results": "<html>no tiles</html>"})
        res = ats.fetch_successfactors("jobs.sap.com")
        assert res is not None and res[1] == []


# --------------------------------------------------------------- registration
class TestRegistration:
    def test_every_fetcher_has_a_name_and_a_source_domain(self):
        """A code present in one map and missing from another produces jobs labelled '?' in
        every metric, which is invisible until someone reads a dashboard."""
        assert set(ats.FETCHERS) == set(ats.ATS_NAME) == set(ats.ATS_SOURCE)

    def test_new_codes_are_registered(self):
        for code in ("ic", "tk", "sf", "hb", "tl"):
            assert code in ats.FETCHERS

    def test_dateless_platforms_are_declared(self):
        assert "tk" in ats.ATS_DATELESS
        assert ats.ATS_DATELESS <= set(ats.FETCHERS)
