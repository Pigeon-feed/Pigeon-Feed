"""Unit coverage for the Oracle Recruiting Cloud source (added 2026-08-29).

The failure modes pinned here are the ones that are SILENT in production:

  1. The finder expression. Oracle's `finder=findReqs;a=b,c=d` is one query parameter whose
     internal `;` `,` `=` must survive urlencode. Percent-encoding them yields a 400 that
     looks exactly like "this tenant has no API".
  2. `expand=requisitionList`. Without it the response is still 200 with a valid `items`
     array -- it simply has no rows in it, so every board reads as empty.
  3. The India location facet vs. the keyword. `keyword=India` is full-text and returns
     Singapore and Nashville; only `selectedLocationsFacet` is the geo filter.
  4. Paging that terminates. An API that ignores `offset` must not spin to the page cap.

No network is touched.
"""
import pytest

from src.sources import oracle


def _row(rid, title="Senior Engineer", loc="BENGALURU, KARNATAKA, India",
         posted="2026-08-28", secondary=()):
    return {"Id": rid, "Title": title, "PrimaryLocation": loc, "PostedDate": posted,
            "ShortDescriptionStr": "", "JobType": "Full-time",
            "secondaryLocations": [{"Name": n} for n in secondary]}


def _payload(rows, total):
    return {"items": [{"TotalJobsCount": total, "requisitionList": rows}]}


@pytest.fixture
def stub_api(monkeypatch):
    """Route `_get_json` at a function of the URL, and record every URL requested."""
    calls = []

    def make(handler):
        def _get_json(url, timeout=30):
            calls.append(url)
            return handler(url) if callable(handler) else handler
        monkeypatch.setattr(oracle, "_get_json", _get_json)
        return calls

    return make


# --------------------------------------------------------------- the finder
class TestFinder:
    def test_delimiters_are_not_percent_encoded(self, stub_api):
        calls = stub_api(_payload([_row("1")], 1))
        oracle.fetch("h.oraclecloud.com", "CX_1", pages=1)
        url = calls[0]
        assert "finder=findReqs;siteNumber=CX_1" in url
        assert "%3B" not in url and "%2C" not in url

    def test_expand_asks_for_the_requisition_list(self, stub_api):
        calls = stub_api(_payload([_row("1")], 1))
        oracle.fetch("h.oraclecloud.com", "CX_1", pages=1)
        assert "expand=requisitionList" in calls[0]

    def test_sorts_newest_first(self, stub_api):
        calls = stub_api(_payload([_row("1")], 1))
        oracle.fetch("h.oraclecloud.com", "CX_1", pages=1)
        assert "sortBy=POSTING_DATES_DESC" in calls[0]

    def test_india_is_a_location_facet_not_a_keyword(self, stub_api):
        """`keyword=India` matched postings in Singapore and Nashville on a live tenant. If
        this ever becomes a keyword the India gate starts seeing the whole world."""
        calls = stub_api(_payload([_row("1")], 1))
        oracle.fetch("h.oraclecloud.com", "CX_1", pages=1, location_id="300000000106947")
        assert "selectedLocationsFacet=300000000106947" in calls[0]
        assert "keyword=" not in calls[0]


def _facets(nodes):
    return {"items": [{"locationsFacet": nodes}]}


class TestLocationFacetResolution:
    """The id is PER-TENANT. Hardcoding one returned 0 rows on 7 of 8 live tenants, and a
    0-row board reads as healthy-but-empty — so the platform dies quietly. These pin the
    resolution and, more importantly, the fallback."""

    def setup_method(self):
        oracle._loc_cache.clear()

    def test_reads_this_tenants_own_id(self, stub_api):
        stub_api(_facets([{"Name": "United States", "Id": 1},
                          {"Name": "India", "Id": 300000000289360}]))
        assert oracle.resolve_location_id("h", "CX_1") == "300000000289360"

    def test_finds_a_nested_node(self, stub_api):
        stub_api(_facets([{"Name": "APAC", "Id": 9,
                           "Locations": [{"Name": "India", "Id": 42}]}]))
        assert oracle.resolve_location_id("h", "CX_1") == "42"

    def test_name_match_is_exact_never_substring(self, stub_api):
        """The tree carries "Indiana, United States" and "BENGALURU, KARNATAKA, India" beside
        "India". A substring test would scope the whole board to one US state or one city."""
        stub_api(_facets([{"Name": "Indiana, United States", "Id": 1},
                          {"Name": "BENGALURU, KARNATAKA, India", "Id": 2}]))
        assert oracle.resolve_location_id("h", "CX_1") is None

    def test_tenant_without_the_node_resolves_to_none(self, stub_api):
        """A legitimate answer, not an error: this tenant has no India presence. The caller
        fetches unscoped and lets is_india filter — more requests, never a silent zero."""
        stub_api(_facets([{"Name": "United States", "Id": 1}]))
        assert oracle.resolve_location_id("h", "CX_1") is None

    def test_a_real_answer_is_cached(self, stub_api):
        calls = stub_api(_facets([{"Name": "India", "Id": 7}]))
        oracle.resolve_location_id("h", "CX_1")
        oracle.resolve_location_id("h", "CX_1")
        assert len(calls) == 1

    def test_a_transport_failure_is_not_cached(self, stub_api):
        """Otherwise one blip pins the tenant to unscoped fetches for the life of the process."""
        calls = stub_api(lambda url: None)
        oracle.resolve_location_id("h", "CX_1")
        oracle.resolve_location_id("h", "CX_1")
        assert len(calls) == 2

    def test_two_tenants_do_not_share_an_id(self, stub_api):
        """The whole bug in one assertion."""
        def handler(url):
            return _facets([{"Name": "India", "Id": 111 if "CX_A" in url else 222}])
        stub_api(handler)
        assert oracle.resolve_location_id("h", "CX_A") == "111"
        assert oracle.resolve_location_id("h", "CX_B") == "222"

    def test_no_location_id_means_no_facet(self, stub_api):
        calls = stub_api(_payload([_row("1")], 1))
        oracle.fetch("h.oraclecloud.com", "CX_1", pages=1, location_id=None)
        assert "selectedLocationsFacet" not in calls[0]


# --------------------------------------------------------------- rows
class TestRows:
    def test_builds_a_job_unique_deterministic_url(self):
        """job _id is md5(url). The URL must depend on the requisition id, and must not change
        between runs -- a varying URL re-inserts the same posting forever."""
        rows = [_row("111"), _row("222")]
        with_stub = {"items": [{"TotalJobsCount": 2, "requisitionList": rows}]}
        import src.sources.oracle as m
        m._get_json = lambda url, timeout=30: with_stub
        out, _total = m.fetch("h.oraclecloud.com", "CX_1", pages=1)
        urls = [j["url"] for j in out]
        assert len(set(urls)) == 2
        assert urls[0].endswith("/sites/CX_1/job/111")

    def test_secondary_locations_are_visible_to_the_india_gate(self):
        """A global req filed under a US primary with Bengaluru as a secondary is a real India
        job. Reading only PrimaryLocation drops it silently."""
        loc = oracle._location_of(_row("1", loc="Austin, TX, United States",
                                       secondary=("Bengaluru, India",)))
        assert "Austin" in loc and "Bengaluru, India" in loc

    def test_missing_date_stays_none(self, stub_api):
        stub_api(_payload([_row("1", posted=None)], 1))
        out, _ = oracle.fetch("h.oraclecloud.com", "CX_1", pages=1)
        assert out[0]["posted"] is None


# --------------------------------------------------------------- paging
class TestPaging:
    def test_stops_at_the_declared_total(self, stub_api):
        calls = stub_api(_payload([_row(str(i)) for i in range(oracle.PAGE_SIZE)],
                                  oracle.PAGE_SIZE))
        out, total = oracle.fetch("h.oraclecloud.com", "CX_1", pages=5)
        assert total == oracle.PAGE_SIZE
        assert len(calls) == 1              # one page held everything the API declared

    def test_follows_a_second_page(self, stub_api):
        pages = {0: _payload([_row(str(i)) for i in range(oracle.PAGE_SIZE)], oracle.PAGE_SIZE + 3),
                 oracle.PAGE_SIZE: _payload([_row("x1"), _row("x2"), _row("x3")],
                                            oracle.PAGE_SIZE + 3)}

        def handler(url):
            off = int(url.split("offset=")[1].split(",")[0].split("&")[0])
            return pages.get(off)

        stub_api(handler)
        out, total = oracle.fetch("h.oraclecloud.com", "CX_1", pages=5)
        assert len(out) == oracle.PAGE_SIZE + 3

    def test_replayed_page_terminates_the_loop(self, stub_api):
        """An API that ignores `offset` would otherwise page to the cap collecting duplicates."""
        calls = stub_api(_payload([_row("same")], 999))
        out, _ = oracle.fetch("h.oraclecloud.com", "CX_1", pages=10)
        assert len(out) == 1
        assert len(calls) == 2              # first page, then the detected replay


# --------------------------------------------------------------- health verdict
class TestHealthVerdict:
    def test_unreachable_board_raises_rather_than_looking_empty(self, stub_api):
        """An empty list would be recorded as `ok=True, india_count=0`, which leaves failures
        at 0 and lets the probation cadence park a broken board instead of backing it off."""
        stub_api(lambda url: None)
        with pytest.raises(oracle.BoardUnreachable):
            oracle.fetch("h.oraclecloud.com", "CX_1", pages=1)

    def test_live_board_with_zero_postings_is_not_a_failure(self, stub_api):
        stub_api(_payload([], 0))
        out, total = oracle.fetch("h.oraclecloud.com", "CX_1", pages=1)
        assert out == [] and total == 0

    def test_missing_requisition_list_is_a_transport_failure(self, stub_api):
        """The `expand` trap: 200 with a well-formed body that simply has no rows key. Treating
        that as "no jobs" would mark every board healthy-but-empty forever."""
        stub_api({"items": [{"TotalJobsCount": 5}]})
        with pytest.raises(oracle.BoardUnreachable):
            oracle.fetch("h.oraclecloud.com", "CX_1", pages=1)


# --------------------------------------------------------------- sites
def _sites(*records):
    return {"items": list(records)}


def _site(number, status="ORA_ACTIVE", name="Careers", seq=None):
    r = {"SiteNumber": number, "StatusCode": status, "SiteName": name}
    if seq is not None:
        r["SequenceNumber"] = seq
    return r


class TestSiteEnumeration:
    """ORC lists its own sites, so nothing here guesses site numbers the way the Workday
    prober guesses site names. What it must get right is WHICH site to use."""

    def test_picks_the_active_site(self, stub_api):
        stub_api(_sites(_site("CX_1", "ORA_INACTIVE"), _site("CX_45001", "ORA_ACTIVE")))
        assert oracle.active_site("h") == "CX_45001"

    def test_inactive_sites_are_never_chosen(self, stub_api):
        """Decommissioned sites still answer the jobs API perfectly -- their names say what
        they are ("FOR REFERENCE ONLY - REPLACED BY", "Backup", "Baseline DO NOT UPDATE") but
        probing cannot tell them apart. StatusCode is the only discriminator."""
        stub_api(_sites(_site("CX_1", "ORA_INACTIVE", "Backup 19Jan25"),
                        _site("CX_2", "ORA_INACTIVE", "FOR REFERENCE ONLY")))
        assert oracle.active_site("h") is None

    def test_several_active_sites_resolve_stably(self, stub_api):
        """One live tenant runs three active sites, all serving identical requisitions. The
        choice must not churn between runs or the catalog rewrites itself every sweep."""
        stub_api(_sites(_site("CX_2001", seq=3), _site("CX_1001", seq=1), _site("CX_1002", seq=2)))
        assert oracle.active_site("h") == "CX_1001"
        assert oracle.active_site("h") == "CX_1001"

    def test_unreadable_tenant_is_none_not_a_guess(self, stub_api):
        stub_api(lambda url: None)
        assert oracle.list_sites("h") == []
        assert oracle.active_site("h") is None

    def test_a_site_without_a_number_is_ignored(self, stub_api):
        stub_api(_sites({"StatusCode": "ORA_ACTIVE", "SiteName": "broken"},
                        _site("CX_9")))
        assert oracle.active_site("h") == "CX_9"


# --------------------------------------------------------------- probe
class TestProbe:
    def test_fails_closed_on_anything_unparseable(self, stub_api):
        stub_api(lambda url: None)
        ok, total = oracle.probe("h.oraclecloud.com", "CX_1")
        assert ok is False and total is None

    def test_accepts_a_real_site(self, stub_api):
        stub_api(_payload([_row("1")], 42))
        ok, total = oracle.probe("h.oraclecloud.com", "CX_1")
        assert ok is True and total == 42


# --------------------------------------------------------------- experience
class TestExperience:
    def test_listing_teaser_avoids_the_detail_call(self, monkeypatch):
        """The cheapest win: when the short description already states a number, the detail
        GET is not spent at all."""
        spent = []
        monkeypatch.setattr(oracle, "fetch_jd",
                            lambda *a, **k: spent.append(a) or "9-9 years")
        jobs = [{"id": "1", "short": "Looking for 5+ years of experience."}]
        oracle.fetch_jds("h", "CX_1", jobs, jitter=(0, 0))
        assert jobs[0]["experience"] and not spent

    def test_detail_is_used_when_the_teaser_says_nothing(self, monkeypatch):
        monkeypatch.setattr(oracle, "fetch_jd", lambda *a, **k: "3-5 years")
        jobs = [{"id": "1", "short": ""}]
        oracle.fetch_jds("h", "CX_1", jobs, jitter=(0, 0))
        assert jobs[0]["experience"] == "3-5 years"

    def test_detail_finder_quotes_the_id_and_uses_the_details_resource(self, stub_api):
        """`recruitingCEJobRequisitions` with a detail finder answers 400; the detail lives on
        `recruitingCEJobRequisitionDetails` and the id must be quoted."""
        calls = stub_api({"items": [{"ExternalQualificationsStr": "5 years required"}]})
        oracle.fetch_jd("h.oraclecloud.com", "CX_1", "340500")
        assert "recruitingCEJobRequisitionDetails" in calls[0]
        assert 'Id="340500"' in calls[0] or "Id=%22340500%22" in calls[0]

    def test_boilerplate_blocks_are_not_read_as_requirements(self, stub_api):
        """CorporateDescriptionStr is the identical "about us" text on every req. Feeding it to
        the experience parser makes it fire on a company fact instead of a requirement."""
        stub_api({"items": [{"CorporateDescriptionStr": "Oracle has 40 years of experience.",
                             "ExternalQualificationsStr": ""}]})
        assert oracle.fetch_jd("h.oraclecloud.com", "CX_1", "1") is None
