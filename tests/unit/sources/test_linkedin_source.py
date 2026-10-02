"""Our own LinkedIn client — parsing, verdicts, paging and the detail budget.

Driven from REAL saved LinkedIn responses (`fixtures/linkedin_*.html`, captured 2026-08-06),
not from hand-written HTML. That is deliberate: the whole reason this module exists is that
python-jobspy's selectors quietly stopped matching what LinkedIn sends, and a test built from
markup we invented ourselves would have passed right through that. When LinkedIn changes its
markup these tests must fail, which is the signal we never had before.
"""
import pathlib
import re

import pytest

from src.config import Config

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
SEARCH_HTML = (FIXTURES / "linkedin_search.html").read_text(encoding="utf-8")
DETAIL_HTML = (FIXTURES / "linkedin_detail.html").read_text(encoding="utf-8")
EMPTY_HTML = (FIXTURES / "linkedin_empty.html").read_text(encoding="utf-8")

ALL_NEW = lambda hs: set(hs)          # noqa: E731 - every url is unseen


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """Pacing is real in production and pure delay in a test."""
    monkeypatch.setattr("src.sources.linkedin.time.sleep", lambda *_: None)


@pytest.fixture
def li():
    from src.sources import linkedin
    return linkedin


def _target(slug="software engineer|Bengaluru, India"):
    return {"id": f"jobspy:linkedin:{slug}:1", "source": "jobspy", "kind": "linkedin",
            "slug": slug, "page": 1}


def _http(pages, detail=DETAIL_HTML, calls=None):
    """A fake transport. `pages` is a list of (status, body) served in order to the SEARCH
    endpoint; every detail request gets `detail`."""
    seq = list(pages)

    def get(url, params=None):
        (calls if calls is not None else []).append(url)
        if "jobPosting" in url:
            return detail if isinstance(detail, tuple) else (200, detail)
        return seq.pop(0) if seq else (200, EMPTY_HTML)
    return get


def _distinct_page(n):
    """The saved fixture with every job id shifted, so page N carries different jobs.

    Serving the identical page twice is not a realistic walk -- and it is separately covered by
    `test_a_repeated_page_ends_the_walk_instead_of_looping`. The id appears in both the urn and
    the canonical url, and rewriting the digit run keeps the two consistent.
    """
    return re.sub(r"\d{10}", lambda m: str(int(m.group()) + n * 1000), SEARCH_HTML)


class TestDurableDetailOutcomes:
    @pytest.mark.parametrize("status", [404, 410])
    def test_a_removed_posting_is_terminal_gone(self, li, status):
        row, outcome = li.fetch_detail(
            {"id": "123"}, http=lambda *_: (status, ""))
        assert row is None and outcome == "gone"

    @pytest.mark.parametrize("status", [403, 429])
    def test_route_refusals_stay_retryable(self, li, status):
        row, outcome = li.fetch_detail(
            {"id": "123"}, http=lambda *_: (status, ""))
        assert row is None and outcome == f"blocked_{status}"

    def test_transport_and_other_http_failures_are_distinct_retry_debt(self, li):
        assert li.fetch_detail({"id": "123"}, http=lambda *_: (503, "")) == (
            None, "retry_http")

        def timeout(*_):
            raise TimeoutError("phone unavailable")

        assert li.fetch_detail({"id": "123"}, http=timeout) == (
            None, "retry_transport")

    def test_200_with_a_parsed_description_is_complete_even_without_experience(self, li):
        row, outcome = li.fetch_detail(
            {"id": "123", "title": "Backend Engineer"},
            http=lambda *_: (200, DETAIL_HTML.replace("3-5 years", "experience welcome")),
        )
        assert outcome == "complete"
        assert row["detail_pending"] is False
        assert row.get("role_evidence_raw") and row.get("extra")

    def test_200_without_a_parseable_description_is_schema_debt(self, li):
        assert li.fetch_detail({"id": "123"}, http=lambda *_: (200, "<html></html>")) == (
            None, "schema_failure")


class TestTheCardCarriesWhatJobspyLost:
    """Each of these is a field measured present on the live board and absent from jobspy."""

    def _first(self, li):
        rows, _meta = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                      results=10, detail_budget=0)
        assert rows, "the saved fixture must still parse"
        return rows[0]

    def test_every_row_has_the_core_fields(self, li):
        rows, meta = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                     results=10, detail_budget=0)
        assert meta["verdict"] == li.OK
        assert len(rows) == 10
        for r in rows:
            assert r["title"] and r["url"] and r["location"]
            assert r["url"].startswith("http")
            assert "?" not in r["url"], "tracking query must be stripped"

    def test_the_id_comes_from_the_urn_not_the_url_text(self, li):
        r = self._first(li)
        assert r["id"].isdigit() and len(r["id"]) >= 8
        assert r["id"] in r["url"], "the fixture's urn id should also appear in its canonical url"

    def test_the_posting_date_survives_on_fresh_jobs(self, li):
        """The defect this module was built for. LinkedIn marks anything inside ~24h with
        `job-search-card__listdate--new`; jobspy matches only `job-search-card__listdate` and
        so returns NO date for the freshest jobs. Measured: 59 of 60 in a 24h window."""
        assert "listdate--new" in SEARCH_HTML, "fixture must contain the class jobspy misses"
        rows, _ = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                  results=10, detail_budget=0)
        dated = [r for r in rows if r["published"] is not None]
        assert len(dated) == len(rows), "every fresh card must keep its date"

    def test_the_hour_is_kept_not_truncated_to_a_date(self, li):
        """The relative text ("4 hours ago") is more precise than the `datetime` attribute
        ("2026-08-06"), so it must win. jobspy reads only the attribute."""
        rows, _ = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                  results=10, detail_budget=0)
        hourly = [r for r in rows
                  if re.search(r"\b(hour|minute)", r.get("posted_text", ""), re.I)]
        assert hourly, "fixture should contain hour-precision cards"
        assert any(r["published"].hour or r["published"].minute for r in hourly), \
            "an hours-ago card must not collapse to midnight"

    def test_relative_hour_precision_survives_the_search_row(self, li):
        row = self._first(li)
        assert row["posted_text"] == row["source_posted_value"]
        assert row["publication_precision"] == "hour"
        assert row["publication_provenance"] == "linkedin.relative_text"

    def test_date_attribute_fallback_is_day_precision(self, li):
        from bs4 import BeautifulSoup
        html = ('<div class="base-search-card" data-entity-urn="urn:li:jobPosting:123">'
                '<a class="base-card__full-link" href="https://linkedin.com/jobs/view/123"></a>'
                '<h3 class="base-search-card__title">Engineer</h3>'
                '<time datetime="2026-09-05">unrecognized posting label</time></div>')
        row = li._card_row(BeautifulSoup(html, "html.parser").div, "India")
        assert row["publication_precision"] == "day"
        assert row["source_posted_value"] == "2026-09-05"

    def test_location_is_city_level(self, li):
        """LinkedIn states the city itself -- 91.7% "City, State, India" measured over 60 fresh
        jobs. None of Indeed's query-city reconstruction is needed."""
        rows, _ = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                  results=10, detail_budget=0)
        assert sum(1 for r in rows if r["location"].count(",") >= 1) >= 8

    def test_published_is_a_real_date_or_none_never_now(self, li):
        """The guardrail every source shares: an undated job stamped now() would jump the
        freshness gate and be delivered as new."""
        html = SEARCH_HTML.replace("<time", "<notatime").replace("</time>", "</notatime>")
        rows, _ = li.fetch_target(_target(), ALL_NEW, http=_http([(200, html)]),
                                  results=10, detail_budget=0)
        assert rows and all(r["published"] is None for r in rows)


class TestVerdicts:
    """A refusal is an HTTP status here, not a log line to be scraped out of a library."""

    def test_rows_are_ok(self, li):
        _r, meta = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                   results=10, detail_budget=0)
        assert meta["verdict"] == li.OK and meta["rows_seen"] == 10

    def test_a_26_byte_body_is_a_real_empty_not_a_failure(self, li):
        rows, meta = li.fetch_target(_target(), ALL_NEW, http=_http([(200, EMPTY_HTML)]),
                                     results=10, detail_budget=0)
        assert rows == [] and meta["verdict"] == li.EMPTY

    @pytest.mark.parametrize("status", [403, 429, 999, 503])
    def test_a_refusal_is_blocked(self, li, status):
        _r, meta = li.fetch_target(_target(), ALL_NEW, http=_http([(status, "")]),
                                   results=10, detail_budget=0)
        assert meta["verdict"] == li.BLOCKED
        assert str(status) in meta["blocked_reason"]

    def test_an_unexpected_status_is_broken_not_blocked(self, li):
        """404 means the endpoint moved. That is our problem, and it must alert rather than
        quietly back the target off as if LinkedIn had refused us."""
        _r, meta = li.fetch_target(_target(), ALL_NEW, http=_http([(404, "")]),
                                   results=10, detail_budget=0)
        assert meta["verdict"] == li.BROKEN

    def test_a_full_body_with_no_cards_is_broken_not_empty(self, li):
        """The silent-failure class this whole tier exists to prevent. If LinkedIn renames its
        card class, every query returns zero -- and reading that as "no new jobs" would hide a
        total outage behind a healthy-looking queue."""
        html = SEARCH_HTML.replace("base-search-card", "base-search-CHANGED")
        _r, meta = li.fetch_target(_target(), ALL_NEW, http=_http([(200, html)]),
                                   results=10, detail_budget=0)
        assert meta["verdict"] == li.BROKEN
        assert "markup" in meta["blocked_reason"]

    def test_a_dead_proxy_is_proxy_error_not_broken(self, li):
        """A phone that is off is not a broken scraper -- the two have opposite fixes, and
        confusing them is what benched neither proxy in the first live jobspy run."""
        def boom(url, params=None):
            raise OSError("Max retries exceeded: Unable to connect to proxy (ConnectTimeout)")
        _r, meta = li.fetch_target(_target(), ALL_NEW, http=boom, results=10, detail_budget=0)
        assert meta["verdict"] == li.PROXY_ERROR

    def test_an_unexpected_exception_is_broken(self, li):
        def boom(url, params=None):
            raise ValueError("something structural")
        _r, meta = li.fetch_target(_target(), ALL_NEW, http=boom, results=10, detail_budget=0)
        assert meta["verdict"] == li.BROKEN


class TestPaging:
    def test_start_advances_by_the_page_size(self, li):
        """jobspy does `start += len(running_total)`, so it requests 0, 10, 30, 60, 100 and
        never fetches rows 20-29, 40-59, 70-99. Ours must walk every offset."""
        seen = []

        def get(url, params=None):
            if "jobPosting" in url:
                return 200, DETAIL_HTML
            seen.append(params["start"])
            return 200, _distinct_page(len(seen)) if len(seen) <= 3 else EMPTY_HTML

        li.fetch_target(_target(), ALL_NEW, http=get, results=30, detail_budget=0)
        assert seen == [0, 10, 20], f"expected a contiguous walk, got {seen}"

    def test_it_stops_at_the_depth_budget(self, li):
        pages = []

        def get(url, params=None):
            pages.append(params["start"])
            return 200, _distinct_page(len(pages))

        rows, _ = li.fetch_target(_target(), ALL_NEW, http=get, results=15, detail_budget=0)
        assert len(rows) == 15
        assert len(pages) == 2, "15 rows needs two pages of ten, not three"

    def test_an_empty_page_ends_the_walk(self, li):
        rows, meta = li.fetch_target(
            _target(), ALL_NEW, http=_http([(200, SEARCH_HTML), (200, EMPTY_HTML)]),
            results=50, detail_budget=0)
        assert len(rows) == 10 and meta["verdict"] == li.OK

    def test_a_repeated_page_ends_the_walk_instead_of_looping(self, li):
        """LinkedIn sometimes serves the same rows at a higher offset. Without the id check
        that is an infinite walk that spends the whole tick on ten jobs."""
        rows, meta = li.fetch_target(
            _target(), ALL_NEW, http=_http([(200, SEARCH_HTML)] * 6),
            results=50, detail_budget=0)
        assert len(rows) == 10
        assert meta["pages"] <= 3

    def test_the_recency_window_is_sent(self, li):
        got = {}

        def get(url, params=None):
            got.update(params or {})
            return 200, EMPTY_HTML

        li.fetch_target(_target(), ALL_NEW, http=get, results=10, hours=6, detail_budget=0)
        assert got["f_TPR"] == "r21600"
        assert got["sortBy"] == "DD", "newest first: the product is about being early"


class TestTheSeenCacheIsConsultedBeforeAnyWork:
    def test_known_urls_are_dropped(self, li):
        rows, meta = li.fetch_target(_target(), lambda hs: set(), http=_http([(200, SEARCH_HTML)]),
                                     results=10, detail_budget=5)
        assert rows == [] and meta["rows_seen"] == 10 and meta["new_rows"] == 0

    def test_no_detail_request_for_a_fully_seen_page(self, li):
        """The detail fragment is one request per JOB and is the dominant cost of this source.
        Spending it on jobs we already have would be the most expensive possible no-op."""
        calls = []
        li.fetch_target(_target(), lambda hs: set(), http=_http([(200, SEARCH_HTML)], calls=calls),
                        results=10, detail_budget=5)
        assert not [c for c in calls if "jobPosting" in c]


class TestDetailEnrichment:
    def test_it_reads_the_structured_block(self, li):
        rows, meta = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                     results=10, detail_budget=3)
        enriched = [r for r in rows if r.get("extra")]
        assert enriched, "the saved detail fragment must still parse"
        r = enriched[0]
        assert len(r["extra"]) <= 400
        assert r["experience"] or r.get("job_function")

    def test_the_budget_bounds_the_requests(self, li):
        calls = []
        li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)], calls=calls),
                        results=10, detail_budget=3)
        assert len([c for c in calls if "jobPosting" in c]) == 3

    def test_only_an_explicit_year_count_in_the_title_is_decisive(self, li):
        """The cost-control rule, and it is a quality rule first.

        A SENIORITY WORD used to count as decisive, and it does not. Re-fetching the public
        description of 72 such live jobs on 2026-08-27, the title guess agreed with the JD
        ZERO times: "Senior Software Engineer" asked for 3+ years, "Cloud Engineer, Senior
        Associate" for 2-4, "Junior Software Engineer" for 3-4 -- against the 5-100 and 0-1
        the feed was asserting. Only a real number in the title places the experience."""
        for undecided in ("Software Engineer", "Senior Backend Engineer",
                          "Software Engineer Intern", "Junior Data Analyst",
                          "Lead DevOps Engineer", "Fresher QA Engineer", "SDE-2"):
            assert li.needs_detail(undecided) is True, undecided
        for decisive in ("Java Developer - 5 years", "Python Dev (3-5 yrs)",
                         "Backend Engineer 8+ years"):
            assert li.needs_detail(decisive) is False, decisive

    def test_only_the_undecided_rows_are_fetched(self, li):
        calls = []
        rows, meta = li.fetch_target(_target(), ALL_NEW,
                                     http=_http([(200, SEARCH_HTML)], calls=calls),
                                     results=10, detail_budget=20)
        undecided = [r for r in rows if li.needs_detail(r["title"])]
        assert len([c for c in calls if "jobPosting" in c]) == len(undecided)
        assert meta["detail_skipped"] == len(rows) - len(undecided)

    def test_deferred_detail_is_reported(self, li):
        """Rows we could not afford to enrich go out with an unknown experience. That is a
        QUALITY number, not a pacing detail, so it must be visible per tick."""
        _r, meta = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                   results=10, detail_budget=1)
        assert meta["detail_calls"] == 1
        assert meta["detail_deferred"] >= 1

    def test_zero_budget_makes_no_detail_call(self, li):
        calls = []
        li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)], calls=calls),
                        results=10, detail_budget=0)
        assert not [c for c in calls if "jobPosting" in c]

    def test_the_seniority_tier_is_mapped_never_passed_through_raw(self, li):
        """LinkedIn publishes the same seven labels SmartRecruiters does, and
        `normalize_experience` matches none of "Not Applicable", "Associate" or "Executive" --
        each falls through to `s[:40]` and reaches a subscriber as its own experience band.
        Measured in dev Mongo 2026-08-07: 5 jobs banded "Associate", and "Not Applicable" is
        LinkedIn's DEFAULT (6 of 8 in the first live sample)."""
        row = {"title": "Software Engineer", "experience": None}
        li._apply_detail(row, {"seniority": "Not Applicable"})
        assert row["experience"] is None, "the default tier says nothing and must stay unknown"

        row = {"title": "Software Engineer", "experience": None}
        li._apply_detail(row, {"seniority": "Associate"})
        assert row["experience"] == "Entry-level", "must be a canonical band, not the raw label"

        row = {"title": "Software Engineer", "experience": None}
        li._apply_detail(row, {"seniority": "Entry level"})
        assert row["experience"] == "Entry-level"

    def test_the_jd_outranks_the_seniority_label(self, li):
        row = {"title": "Software Engineer", "experience": None}
        li._apply_detail(row, {"description": "We need 3-5 years of backend experience.",
                               "seniority": "Mid-Senior level"})
        assert "3" in (row["experience"] or "")

    def test_a_refused_detail_call_keeps_the_rows(self, li):
        """A 429 on the detail fragment must not discard a page of good search rows."""
        rows, meta = li.fetch_target(_target(), ALL_NEW,
                                     http=_http([(200, SEARCH_HTML)], detail=(429, "")),
                                     results=10, detail_budget=5)
        assert len(rows) == 10
        assert meta["verdict"] == li.OK

    def test_the_session_outlives_enrichment(self, li, monkeypatch):
        """Found on a live run, not by any test here. The session was closed in a `finally` at
        the end of the PAGE WALK, so every detail request afterwards raised SessionClosed --
        and because a failed detail call correctly keeps its rows, the tick still reported
        `verdict=ok` with 75/75 rows while experience, description and job function were 0%.

        A silent quality loss behind a healthy verdict is exactly the failure class this tier
        exists to prevent, so the session's lifetime is pinned.
        """
        closed = []

        class _Sess:
            headers = {}
            proxies = {}

            def get(self, url, params=None, timeout=None):
                if closed:
                    raise RuntimeError("SessionClosed")

                class R:
                    status_code = 200
                    text = DETAIL_HTML if "jobPosting" in url else SEARCH_HTML
                return R()

            def close(self):
                closed.append(True)

        monkeypatch.setattr(li, "_session", lambda proxy_url=None: _Sess())
        rows, meta = li.fetch_target(_target(), ALL_NEW, results=10, detail_budget=3)
        assert meta["detail_calls"] == 3, "detail must run while the session is still open"
        assert [r for r in rows if r.get("extra")], "enrichment must actually land"
        assert closed, "and the session must still be closed afterwards"

    def test_a_raising_detail_call_keeps_the_rows(self, li):
        def get(url, params=None):
            if "jobPosting" in url:
                raise OSError("connection reset")
            return 200, SEARCH_HTML
        rows, meta = li.fetch_target(_target(), ALL_NEW, http=get, results=10, detail_budget=5)
        assert len(rows) == 10 and meta["verdict"] == li.OK


class TestTheSeam:
    def test_jobspy_dispatches_linkedin_to_our_client(self, li):
        from src.sources import jobspy as js
        assert js.native_fetcher_for("linkedin") is li.fetch_target

    def test_indeed_and_naukri_each_have_a_native_client(self):
        """Indeed moved to a DATE-sorted native path for broad discovery; Naukri has its own
        token-aware path.  The seam remains per-site."""
        from src.sources import jobspy as js
        assert js.native_fetcher_for("indeed") is not None
        assert js.native_fetcher_for("naukri") is not None

    def test_there_is_no_fallback_to_jobspy_for_linkedin(self):
        """A fallback switch was written and removed. It protects against nothing -- jobspy
        reads the SAME endpoint with the SAME card classes, so a markup change or a refusal
        takes out both paths -- while silently returning rows with no posting date on ~98% of
        fresh jobs. If our parser breaks it has to break loudly."""
        from src.sources import jobspy as js
        assert not hasattr(Config, "LINKEDIN_NATIVE_CLIENT")
        assert js.native_fetcher_for("linkedin") is not None

    def test_the_row_shape_matches_what_the_adapter_maps(self, li):
        """The adapter's `_to_raw` reads these keys. A rename here would silently blank fields
        rather than fail, so the contract is pinned."""
        from src.adapters.jobspy import JobSpyAdapter
        rows, _ = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                  results=10, detail_budget=1)
        job = JobSpyAdapter()._to_raw(rows[0])
        assert job is not None
        assert job.source == "linkedin.com"
        assert job.title and job.url and job.location
        assert job.source_tag.startswith("linkedin:")


class TestPacingCountsTheRequestsOwnLatency:
    """The rate limit is about how often LinkedIn is ASKED, so what matters is the interval
    between request starts -- not idle time added after one finishes.

    In production every request goes through a mobile phone whose measured median latency is
    3.9s. A flat sleep-after would make that 5.4s per request when the link had already spaced
    them by 3.9s, and against the tick's wall-clock guard that is a 2.9h sweep instead of a 2.1h
    one -- the difference between missing and meeting the freshness target.
    """

    def _clock(self, monkeypatch, li):
        now = [0.0]
        slept = []
        monkeypatch.setattr(li.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(li.time, "sleep", lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)))
        return now, slept

    def test_a_slow_link_adds_no_sleep(self, li, monkeypatch):
        now, slept = self._clock(monkeypatch, li)

        def slow(url, params=None):
            now[0] += 3.9          # the request itself already spaced us out
            return 200, EMPTY_HTML

        get = li._paced(slow, 1.5)
        for _ in range(4):
            get("u")
        assert not [s for s in slept if s > 0], f"slept {slept} on a 3.9s link"

    def test_the_first_request_of_a_target_does_not_wait(self, li, monkeypatch):
        """A fresh wrapper is built per target. Starting its clock at 0 made the first request
        wait a full pace against a clock it had never used -- 15s of a 90s guard at 10 targets
        a tick, spent idle before any work happened."""
        now, slept = self._clock(monkeypatch, li)
        get = li._paced(lambda u, p=None: (200, EMPTY_HTML), 1.5)
        get("u")
        assert not [s for s in slept if s > 0], f"first request slept {slept}"

    def test_a_fast_link_still_waits_out_the_pace(self, li, monkeypatch):
        now, slept = self._clock(monkeypatch, li)

        def fast(url, params=None):
            now[0] += 0.5
            return 200, EMPTY_HTML

        get = li._paced(fast, 1.5)
        for _ in range(3):
            get("u")
        assert [round(s, 2) for s in slept if s > 0] == [1.0, 1.0], \
            f"a 0.5s request must still wait the remaining 1.0s, got {slept}"

    def test_the_interval_between_starts_is_never_shorter_than_the_pace(self, li, monkeypatch):
        now, _slept = self._clock(monkeypatch, li)
        starts = []

        def rec(url, params=None):
            starts.append(now[0])
            now[0] += 0.2
            return 200, EMPTY_HTML

        get = li._paced(rec, 1.5)
        for _ in range(5):
            get("u")
        gaps = [round(b - a, 2) for a, b in zip(starts, starts[1:])]
        assert all(g >= 1.5 for g in gaps), gaps


class TestTheSweepMeetsTheFreshnessTarget:
    """LinkedIn's whole reason for existing is being early: a posting collects tens of
    applications within the hour. The product target is every job seen inside 2-3 hours.

    That is a property of (targets x cost per target x budget x wall-clock guard), and all four
    drift independently -- terms get added, the detail rule changes, the guard moves. This pins
    the arithmetic so widening the matrix cannot quietly push the sweep past the target.

    Cost model, measured 2026-08-07:
      2 search requests per target (depth 15 = 2 pages of 10)
      + 1 detail request per row whose title left the experience unknown; 67.5% of rows need
        one, and a target yields ~1-4 new rows per 2h sweep -> ~3 at steady state
    """

    TICK_MIN = 2.0
    GUARD_FRACTION = 0.75
    STEADY_REQUESTS = 5          # 2 search + ~3 detail
    TARGET_HOURS = 3.0           # the outer edge of what the product tolerates

    def _targets(self):
        """The actual target matrix, including country-only cross-domain probes.

        Multiplying every term by every city overstates the queue now that unproven terms start
        at India-only and earn city expansion from measured incremental yield.
        """
        from src.sources import jobspy as js
        return len(js.seed_specs(sites=["linkedin"]))

    def _sweep_hours(self, latency, concurrency, budget):
        from src.config import Config
        guard = self.TICK_MIN * 60 * self.GUARD_FRACTION
        # Pacing is spacing-aware, so a request costs max(latency, pace) -- not their sum.
        per_req = max(latency, Config.LINKEDIN_PACE_SECONDS)
        by_clock = guard * concurrency / (self.STEADY_REQUESTS * per_req)
        per_tick = max(0.1, min(by_clock, budget))
        return self._targets() / per_tick * self.TICK_MIN / 60.0

    def test_a_fast_phone_sweeps_inside_the_target(self):
        """1.3s is proxy_1 measured live on 2026-08-07 (3/3, median 1.3s), and `choose` now
        prefers whichever phone is actually fast -- so this is the case that holds whenever at
        least one phone is healthy."""
        from src.config import Config
        hours = self._sweep_hours(1.3, Config.JOBSPY_PROXY_CONCURRENCY,
                                  Config.JOBSPY_PROXIED_PER_TICK)
        assert hours <= self.TARGET_HOURS, (
            f"{self._targets()} targets sweep in {hours:.1f}h on a fast phone, past the "
            f"{self.TARGET_HOURS}h the product tolerates. Adding terms is not free here.")

    def test_the_reduced_geography_backbone_also_fits_a_slow_phone(self):
        """The source-native geography backbone replaced the title-by-city explosion. Even
        the measured 3.9s phone must now fit the target; residuals are delivery-disabled
        controls and may not silently restore the old production demand."""
        from src.config import Config
        hours = self._sweep_hours(3.9, Config.JOBSPY_PROXY_CONCURRENCY,
                                  Config.JOBSPY_PROXIED_PER_TICK)
        assert hours <= self.TARGET_HOURS, (
            f"the {self._targets()}-root geography manifest needs {hours:.1f}h on a slow "
            f"phone, beyond the {self.TARGET_HOURS}h freshness target")

    def test_spacing_aware_pacing_buys_most_of_the_headroom(self):
        """Guard against a regression to sleeping a flat pace AFTER each request.

        Measured at the 3.9s phone median: spacing-aware sweeps in ~2.1h, the flat sleep-after
        in ~2.9h. Both are inside the 3h the product tolerates -- the flat version does NOT
        blow the target outright, and claiming it did would be overstating the fix. What it
        does is spend the entire margin between the 2h tier floor and the 3h ceiling on idle
        time, leaving nothing for a phone having a bad hour.
        """
        from src.config import Config
        guard = self.TICK_MIN * 60 * self.GUARD_FRACTION
        naive_per_req = 3.9 + Config.LINKEDIN_PACE_SECONDS
        naive_tick = guard * Config.JOBSPY_PROXY_CONCURRENCY / (self.STEADY_REQUESTS * naive_per_req)
        naive_hours = self._targets() / naive_tick * self.TICK_MIN / 60.0
        real_hours = self._sweep_hours(3.9, Config.JOBSPY_PROXY_CONCURRENCY,
                                       Config.JOBSPY_PROXIED_PER_TICK)
        assert real_hours < naive_hours * 0.8, (
            f"spacing-aware {real_hours:.2f}h vs flat-sleep {naive_hours:.2f}h — the fix should "
            f"be worth at least 20%; if it is not, the cost model here has drifted")

    def test_the_depth_covers_a_sweeps_worth_of_new_jobs(self):
        """Measured across 543 targets: new jobs per target within 2h is median 1, p99 7, max 7.
        Depth must clear the p99 with room, or high-volume queries lose their tail every sweep."""
        from src.sources import jobspy as js
        assert js.results_for("linkedin") >= 10, "must clear the measured p99 of 7 with margin"

    def test_the_detail_cap_covers_a_full_page(self):
        """The cap is a safety valve, not a ration. If it is below the depth, some rows go out
        with an unknown experience every single tick -- which the scorer reads as match-all."""
        from src.config import Config
        from src.sources import jobspy as js
        assert Config.LINKEDIN_DETAIL_PER_TARGET >= js.results_for("linkedin")


class TestTheFirstLiveRunThroughARealPhone:
    """Two bugs the 2026-08-07 end-to-end run found that 1,657 unit tests did not. Both needed a
    real mobile proxy to go offline mid-run, which no fake transport reproduces."""

    CURL_MSG = ("Failed to perform, curl: (28) Failed to connect to asc1.proxi.es port 2197 "
                "after 21251 ms: Could not connect to server.")

    def test_a_curl_cffi_timeout_is_a_dead_phone_not_a_broken_scraper(self, li):
        """The markers were written from `requests` wording ("Max retries exceeded", "Unable to
        connect to proxy"). curl_cffi shares none of it, so a phone that went offline was
        reported BROKEN -- which raised a false scraper-broken admin alert, and made
        `pool.report` record the dead proxy as `ok` (15 requests, 0 errors, never benched)."""
        assert not [m for m in li._TRANSPORT_MARKERS
                    if m in "max retries exceeded: unable to connect to proxy"
                    and m in self.CURL_MSG.lower()], "sanity: the OLD markers must not match"

        def dead(url, params=None):
            raise li.TransportError(f"Timeout: {self.CURL_MSG}")

        _r, meta = li.fetch_target(_target(), ALL_NEW, http=dead, results=10, detail_budget=0)
        assert meta["verdict"] == li.PROXY_ERROR, \
            "a phone that is off is not a broken scraper -- the two have opposite fixes"

    def test_the_real_transport_wraps_its_errors(self, li):
        """The type is what makes detection exact. Anything the session raises must arrive as
        TransportError, so no future client's wording has to be guessed at."""
        class _Boom:
            def get(self, *a, **kw):
                raise RuntimeError("some client-specific wording nobody predicted")
        get = li._default_http(_Boom(), 25)
        with pytest.raises(li.TransportError):
            get("https://example.test")

    @pytest.mark.parametrize("msg", [
        CURL_MSG,
        "Max retries exceeded: Unable to connect to proxy (ConnectTimeoutError)",
        "Connection reset by peer",
    ])
    def test_an_injected_client_still_gets_the_marker_net(self, li, msg):
        """Tests and any caller supplying its own `http` cannot raise our type, so the phrase
        list stays as a second net -- now including curl's wording."""
        def dead(url, params=None):
            raise OSError(msg)
        _r, meta = li.fetch_target(_target(), ALL_NEW, http=dead, results=10, detail_budget=0)
        assert meta["verdict"] == li.PROXY_ERROR, msg

    def test_deferred_counts_rows_the_break_left_behind(self, li):
        """`len(need) - budget` only ever saw the budget cap, so it reported ZERO whenever
        enrichment broke early -- and breaking early is what happens when the phone dies, which
        is exactly when this number matters. Live run: 19 rows went out unplaced, log said 0."""
        calls = []

        def flaky(url, params=None):
            if "jobPosting" not in url:
                return 200, SEARCH_HTML
            calls.append(url)
            if len(calls) > 2:
                raise OSError("connection reset")     # the phone drops mid-enrichment
            return 200, DETAIL_HTML

        rows, meta = li.fetch_target(_target(), ALL_NEW, http=flaky, results=10,
                                     detail_budget=20)
        needed = len([r for r in rows if li.needs_detail(r["title"])])
        assert meta["detail_deferred"] == needed - 2, (
            f"2 of {needed} rows were enriched before the break, so "
            f"{needed - 2} went out unplaced; log said {meta['detail_deferred']}")
        assert meta["detail_deferred"] > 0


class TestAFlappingLinkMustNotCostCoverage:
    """A mobile link drops single requests and carries on. Abandoning a target's remaining rows
    on the FIRST miss was measured halving experience coverage on the 2026-08-07 live run --
    ~50% banded against the 92.6% measured on a healthy link -- because every unenriched row
    goes out with an unknown experience, which the scorer reads as match-all."""

    def _flaky(self, fail_on):
        """Detail requests fail on the given 1-based call numbers, succeed otherwise."""
        n = [0]

        def get(url, params=None):
            if "jobPosting" not in url:
                return 200, SEARCH_HTML
            n[0] += 1
            if n[0] in fail_on:
                raise OSError("connection reset")
            return 200, DETAIL_HTML
        return get

    def test_a_single_dropped_request_does_not_abandon_the_target(self, li):
        rows, meta = li.fetch_target(_target(), ALL_NEW, http=self._flaky({2}),
                                     results=10, detail_budget=20)
        needed = len([r for r in rows if li.needs_detail(r["title"])])
        assert meta["detail_calls"] >= needed - 1, (
            f"one dropped request abandoned the target: only {meta['detail_calls']} of "
            f"{needed} rows were attempted")
        assert meta["detail_deferred"] <= 1

    def test_alternating_failures_never_accumulate_to_a_stop(self, li):
        """The counter resets on success, so a link that keeps recovering keeps being used."""
        rows, meta = li.fetch_target(_target(), ALL_NEW, http=self._flaky({1, 3, 5, 7}),
                                     results=10, detail_budget=20)
        needed = len([r for r in rows if li.needs_detail(r["title"])])
        assert meta["detail_calls"] >= needed - 1, "alternating misses should not stop the walk"

    def test_two_in_a_row_is_the_phone_and_stops(self, li):
        """A link that is genuinely gone must not be hammered for every remaining row."""
        rows, meta = li.fetch_target(_target(), ALL_NEW, http=self._flaky(set(range(1, 40))),
                                     results=10, detail_budget=20)
        assert meta["detail_calls"] == 2, \
            f"a dead link must cost 2 requests, not {meta['detail_calls']}"
        needed = len([r for r in rows if li.needs_detail(r["title"])])
        assert meta["detail_deferred"] == needed, "and every unplaced row must be reported"

    def test_the_rows_still_come_back(self, li):
        """Whatever happens to enrichment, the search rows are good and must be kept."""
        rows, meta = li.fetch_target(_target(), ALL_NEW, http=self._flaky(set(range(1, 40))),
                                     results=10, detail_budget=20)
        assert len(rows) == 10 and meta["verdict"] == li.OK


class TestDoubleEncodedEntitiesReachTheReader:
    """LinkedIn double-encodes some titles: the HTML holds `&amp;#8211;`, so BeautifulSoup
    correctly decodes it once to the literal `&#8211;` and stops. That string went to Mongo and
    out to Telegram verbatim -- measured on a live delivery, "DevOps Engineer &#8211; Jenkins |
    Ci/Cd | AWS". Rare (1 of 227) and cosmetic, but it is the part a reader actually sees."""

    def test_a_double_encoded_dash_is_decoded(self, li):
        from bs4 import BeautifulSoup
        node = BeautifulSoup("<h3>DevOps Engineer &amp;#8211; Jenkins</h3>", "html.parser").h3
        assert li._text(node) == "DevOps Engineer \u2013 Jenkins"

    def test_a_real_ampersand_is_left_alone(self, li):
        from bs4 import BeautifulSoup
        for raw, want in (("<h3>R&amp;D Engineer</h3>", "R&D Engineer"),
                          ("<h3>AT&amp;T Network Engineer</h3>", "AT&T Network Engineer"),
                          ("<h3>Data &amp; Analytics Lead</h3>", "Data & Analytics Lead")):
            node = BeautifulSoup(raw, "html.parser").h3
            assert li._text(node) == want

    def test_the_saved_fixture_still_parses_clean(self, li):
        import re as _re
        rows, _ = li.fetch_target(_target(), ALL_NEW, http=_http([(200, SEARCH_HTML)]),
                                  results=10, detail_budget=0)
        for r in rows:
            assert not _re.search(r"&[#a-zA-Z0-9]+;", r["title"]), r["title"]
            assert not _re.search(r"&[#a-zA-Z0-9]+;", r["company"]), r["company"]


def test_scan_mode_fetches_one_search_page_and_returns_a_continuation(li):
    calls = []
    target = dict(_target(), _scan_continuation={"page": 1, "offset": 0,
                                                  "cursor": None, "old_page_streak": 0})
    rows, meta = li.fetch_target(target, ALL_NEW,
                                 http=_http([(200, SEARCH_HTML)], calls=calls),
                                 results=15, detail_budget=20)
    assert meta["pages"] == 1
    assert meta["next_continuation"]["offset"] == li.PAGE_SIZE
    assert len(calls) == 1, "details are separate durable dispatcher units"
    assert any(row["detail_pending"] for row in rows)


# --------------------------------------------------------------- listing archive hook
class TestEveryCardIsArchived:
    def test_cards_past_the_depth_budget_and_known_cards(self, li, archive_spool):
        """`results=2` evaluates two cards and the seen-cache knows both. The archive still
        gets every card LinkedIn sent on the page."""
        cards = len(li._cards(SEARCH_HTML))
        assert cards > 2
        rows, meta = li.fetch_target(_target(), lambda hs: set(), results=2,
                                     http=_http([(200, SEARCH_HTML)]))
        assert rows == [] and meta["rows_seen"] == 2
        stored = archive_spool.rows()
        assert {row["kind"] for row in stored} == {"list"}
        assert stored[0]["source"] == "linkedin.com"
        assert stored[0]["board"] == "software engineer|Bengaluru, India"
        assert all(row["item"]["title"] and row["item"]["url"] for row in stored)
        # One record per distinct card content (company + title + location).
        distinct = {(row["item"].get("company"), row["item"]["title"], row["item"].get("location"))
                    for row in stored}
        assert len(stored) == len(distinct) > 2

    def test_a_detail_page_is_archived_with_its_description(self, li, archive_spool):
        row, outcome = li.fetch_detail(
            {"id": "123", "title": "Backend Engineer", "company": "Acme", "location": "Pune",
             "url": "https://www.linkedin.com/jobs/view/123"},
            http=lambda *_: (200, DETAIL_HTML))
        assert row is not None
        stored = archive_spool.rows()
        assert len(stored) == 1 and stored[0]["kind"] == "detail"
        item = stored[0]["item"]
        assert item["id"] == "123" and item["company"] == "Acme" and item["description"]
