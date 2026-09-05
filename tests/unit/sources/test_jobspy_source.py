"""The jobspy source: verdicts, the block detector, and the search matrix.

The rule this module exists to hold: **empty is not blocked.** Measured 2026-08-04 — when
Naukri refuses us it answers `406 recaptcha required` and python-jobspy returns an EMPTY
DataFrame and raises nothing, so from the caller's side a block is indistinguishable from "no
new jobs today". jobspy does log the reason, to a per-site logger named `JobSpy:<Site>` with
`propagate = False`, which is why only a handler on that exact name can see it.
"""
import logging
import threading
import time

import pytest

from src.sources import jobspy as js


class _Row(dict):
    """Stands in for a pandas Series: jobspy hands us .get()-able rows."""


class _DF:
    def __init__(self, rows):
        self._rows = [_Row(r) for r in rows]

    def __len__(self):
        return len(self._rows)

    def iterrows(self):
        return enumerate(self._rows)


def _target(site="indeed", term="software engineer", location="India"):
    return {"id": f"jobspy:{site}::1", "source": "jobspy", "kind": site,
            "slug": js.make_slug(term, location), "page": 1,
            "poll_tier": "fast", "floor_tier": "fast"}


def _row(i=1, **kw):
    d = {"job_url": f"https://indeed.com/j{i}", "title": f"Backend Engineer {i}",
         "company": "Acme", "location": "Bengaluru, India", "description": "python django",
         "date_posted": "2026-08-01", "job_type": "fulltime"}
    d.update(kw)
    return d


ALL_NEW = lambda hs: set(hs)      # noqa: E731
NONE_NEW = lambda hs: set()       # noqa: E731


def _scraper(rows=(), log=None, raises=None, site="Indeed"):
    """A fake scrape_jobs that can also write to jobspy's per-site logger, the way the real
    library does when a board refuses it."""
    def _fn(**kwargs):
        if raises is not None:
            raise raises
        if log:
            logging.getLogger(f"JobSpy:{site}").error(log)
        return _DF(list(rows))
    return _fn


class TestBlockedIsNotEmpty:
    def test_a_406_recaptcha_is_reported_as_blocked(self):
        """The exact live failure: zero rows, no exception, and the only evidence is the log."""
        _r, meta = js.fetch_target(
            _target("naukri"), ALL_NEW,
            scrape=_scraper(rows=[], log="Naukri API response status code 406 - "
                                         '{"message":"recaptcha required"}', site="Naukri"))
        assert meta["verdict"] == js.BLOCKED
        assert "406" in meta["blocked_reason"]

    def test_a_genuine_empty_is_reported_as_empty(self):
        _r, meta = js.fetch_target(_target(), ALL_NEW, scrape=_scraper(rows=[]))
        assert meta["verdict"] == js.EMPTY and meta["rows_seen"] == 0

    @pytest.mark.parametrize("msg", ["429 Too Many Requests", "403 Forbidden",
                                     "rate limit exceeded", "captcha required"])
    def test_other_refusals_are_blocked_too(self, msg):
        _r, meta = js.fetch_target(_target(), ALL_NEW, scrape=_scraper(rows=[], log=msg))
        assert meta["verdict"] == js.BLOCKED

    def test_an_unexpected_complaint_is_broken_not_blocked(self):
        """A refusal and a shape change need different responses: one wants a new IP, the other
        wants a code fix. Rotating an IP for a schema change would loop forever."""
        _r, meta = js.fetch_target(
            _target(), ALL_NEW, scrape=_scraper(rows=[], log="KeyError parsing job card"))
        assert meta["verdict"] == js.BROKEN

    def test_the_handler_is_removed_afterwards(self):
        """The capture attaches to a global logger; leaking handlers would make every later
        call inherit earlier runs' messages."""
        lg = logging.getLogger("JobSpy:Indeed")
        before = len(lg.handlers)
        js.fetch_target(_target(), ALL_NEW, scrape=_scraper(rows=[_row(1)]))
        assert len(lg.handlers) == before

    def test_a_raised_logger_level_cannot_hide_a_block(self):
        """The log line is the ONLY evidence a refusal happened, so anything that quiets that
        logger turns every block into a healthy-looking EMPTY -- a silent outage across a whole
        board, with the queue reporting it fine. Found for real: a harness that quieted logging
        made Naukri's 406 report as `empty`."""
        logging.getLogger("JobSpy:Naukri").setLevel(logging.CRITICAL)
        try:
            _r, meta = js.fetch_target(
                _target("naukri"), ALL_NEW,
                scrape=_scraper(rows=[], log="406 recaptcha required", site="Naukri"))
            assert meta["verdict"] == js.BLOCKED
        finally:
            logging.getLogger("JobSpy:Naukri").setLevel(logging.NOTSET)

    def test_a_global_logging_disable_cannot_hide_a_block(self):
        logging.disable(logging.CRITICAL)
        try:
            _r, meta = js.fetch_target(
                _target("naukri"), ALL_NEW,
                scrape=_scraper(rows=[], log="406 recaptcha required", site="Naukri"))
            assert meta["verdict"] == js.BLOCKED
        finally:
            logging.disable(logging.NOTSET)

    def test_the_global_disable_is_put_back_afterwards(self):
        """Restoring it matters: leaving logging enabled would flip on every other logger in the
        process as a side effect of one fetch."""
        logging.disable(logging.CRITICAL)
        try:
            js.fetch_target(_target("naukri"), ALL_NEW, scrape=_scraper(rows=[]))
            assert logging.root.manager.disable == logging.CRITICAL
        finally:
            logging.disable(logging.NOTSET)

    def test_one_targets_block_does_not_poison_its_neighbours(self):
        """The watched loggers are global and shared. With several proxied fetches in flight, a
        naive handler sees every message, so ONE blocked target would mark every concurrent target
        blocked -- and a tick of blocks reads as an outage.

        Attribution is by the search term in the URL and NOT by thread id, because `scrape_jobs`
        dispatches each site to its own ThreadPoolExecutor: its records carry that pool's thread,
        never the caller's. Filtering by thread dropped every record and turned a dead proxy into
        a healthy EMPTY -- measured, caller on thread 24480 and every record on 16144.
        """
        from concurrent.futures import ThreadPoolExecutor

        def scrape(**kwargs):
            term = kwargs.get("search_term")
            # Log from a DIFFERENT thread, the way jobspy really does.
            def emit():
                logging.getLogger("urllib3.connectionpool").warning(
                    f"Retrying (Retry(total=2)) after connection broken by "
                    f"'ConnectTimeoutError(...)': /search?keywords="
                    f"{term.replace(' ', '+')}&location=India")
            if term == "bad term":
                t = threading.Thread(target=emit)
                t.start()
                t.join()
                return _DF([])
            time.sleep(0.05)              # keep the calls overlapping
            return _DF([_row(1)])

        def run(term):
            return js.fetch_target(_target("linkedin", term), ALL_NEW, scrape=scrape)[1]["verdict"]

        terms = ["bad term", "good one", "good two", "good three"]
        with ThreadPoolExecutor(max_workers=4) as ex:
            verdicts = list(ex.map(run, terms))
        assert verdicts[0] == js.PROXY_ERROR, "the failing query owns its own failure"
        assert all(v == js.OK for v in verdicts[1:]), f"neighbours poisoned: {verdicts}"

    def test_a_message_naming_another_query_is_ignored(self):
        _r, meta = js.fetch_target(
            _target("linkedin", "software engineer"), ALL_NEW,
            scrape=_scraper(rows=[], site="LinkedIn",
                            log="Retrying: /search?keywords=data+scientist&location=India"))
        assert meta["verdict"] == js.EMPTY, "that failure belonged to a sibling call"

    def test_a_message_with_no_query_at_all_is_kept(self):
        """Naukri's bare `406 recaptcha required` carries no URL, so it cannot be attributed.
        It is site-wide anyway, so applying it to every concurrent Naukri call is correct."""
        _r, meta = js.fetch_target(
            _target("naukri"), ALL_NEW,
            scrape=_scraper(rows=[], site="Naukri", log="406 recaptcha required"))
        assert meta["verdict"] == js.BLOCKED

    def test_a_retry_that_then_succeeded_is_not_a_failure(self):
        """urllib3 warns on every RETRY, and on a mobile link a retry that then works is routine.
        Only a call that came back empty AND complained is a real transport failure."""
        _r, meta = js.fetch_target(
            _target("linkedin"), ALL_NEW,
            scrape=_scraper(rows=[_row(1)], site="LinkedIn",
                            log="Retrying after connection broken by ConnectTimeoutError"))
        assert meta["verdict"] == js.OK

    def test_a_block_returns_no_rows_even_if_some_came_back(self):
        """A partial page during a refusal is not trustworthy."""
        rows, meta = js.fetch_target(
            _target(), ALL_NEW, scrape=_scraper(rows=[_row(1)], log="429 Too Many Requests"))
        assert meta["verdict"] == js.BLOCKED and rows == []


class TestADeadPhoneIsNotABrokenScraper:
    """Found by a live run on 2026-08-05 with both Proxidize phones offline.

    jobspy catches transport failures internally and only LOGS them -- the same swallowing that
    hides a block. So a dead proxy arrived as an empty DataFrame with no exception, matched no
    block marker, and fell through to BROKEN. That single misclassification broke the whole
    degradation chain: the adapter reported the dead phone to the pool as `ok`, so it was never
    benched, never failed over to the second phone and never degraded to Indeed-only; it raised a
    "scraper broken" alert naming the wrong problem; and the throttle recorded a clean tick.
    """

    PROXY_DEAD = ("LinkedIn: HTTPSConnectionPool(host='www.linkedin.com', port=443): Max retries "
                  "exceeded with url: /jobs-guest/jobs/api/seeMoreJobPostings/search (Caused by "
                  "ProxyError('Unable to connect to proxy', ConnectTimeoutError(<HTTPSConnection("
                  "host='asc1.proxi.es', port=2197)>, 'Connection to asc1.proxi.es timed out.')))")

    def test_the_exact_live_message_is_a_proxy_error(self):
        _r, meta = js.fetch_target(
            _target("linkedin"), ALL_NEW,
            scrape=_scraper(rows=[], log=self.PROXY_DEAD, site="LinkedIn"))
        assert meta["verdict"] == js.PROXY_ERROR, "a dead phone is not our bug to fix"

    @pytest.mark.parametrize("msg", [
        "Naukri API request failed: Max retries exceeded (Caused by ProxyError(...))",
        "HTTPSConnectionPool: Read timed out",
        "Connection refused",
        "NewConnectionError: Failed to establish a new connection",
        "SSLError: certificate verify failed",
    ])
    def test_other_transport_failures_too(self, msg):
        _r, meta = js.fetch_target(_target(), ALL_NEW, scrape=_scraper(rows=[], log=msg))
        assert meta["verdict"] == js.PROXY_ERROR

    def test_a_refusal_still_wins_over_retry_noise(self):
        """A real 429 can arrive wrapped in urllib3's retry text. Reading that as a transport
        fault would keep hammering a board that has already said no."""
        _r, meta = js.fetch_target(
            _target(), ALL_NEW,
            scrape=_scraper(rows=[], log="Max retries exceeded: 429 Too Many Requests"))
        assert meta["verdict"] == js.BLOCKED

    def test_a_shape_change_is_still_broken(self):
        """The BROKEN verdict must keep its meaning: our code or the library is wrong."""
        _r, meta = js.fetch_target(
            _target(), ALL_NEW, scrape=_scraper(rows=[], log="KeyError parsing job card"))
        assert meta["verdict"] == js.BROKEN


class TestExceptionsAreClassified:
    def test_a_proxy_error_is_its_own_verdict(self):
        """A dead phone is not a block: the fix is the other proxy, not a new IP."""
        class ProxyError(Exception):
            pass
        _r, meta = js.fetch_target(_target("linkedin"), ALL_NEW,
                                   scrape=_scraper(raises=ProxyError("tunnel failed")))
        assert meta["verdict"] == js.PROXY_ERROR

    def test_any_other_exception_is_broken(self):
        _r, meta = js.fetch_target(_target(), ALL_NEW,
                                   scrape=_scraper(raises=KeyError("NOTAREAL")))
        assert meta["verdict"] == js.BROKEN

    def test_nothing_raises_out_of_fetch_target(self):
        """One bad target must never take down the tick."""
        rows, meta = js.fetch_target(_target(), ALL_NEW,
                                     scrape=_scraper(raises=RuntimeError("boom")))
        assert rows == [] and meta["verdict"] == js.BROKEN

    def test_the_indeed_read_timeout_is_transport_not_a_broken_scraper(self):
        """THE regression, 2026-08-29. python-jobspy RAISED this against Indeed:

            ReadTimeout: HTTPSConnectionPool(host='apis.indeed.com', port=443):
                         Read timed out. (read timeout=10)

        The raised-exception path classified with a two-token check ("Proxy" in the class name)
        while the logged-failure path three lines away read the same wording through the marker
        lists. So the identical failure was PROXY_ERROR when jobspy logged it and BROKEN when
        jobspy raised it. BROKEN means "our code is wrong": it paged a human to go looking for
        an Indeed shape change that never happened, and parked every target it touched.
        """
        class ReadTimeout(Exception):
            pass
        msg = ("HTTPSConnectionPool(host='apis.indeed.com', port=443): "
               "Read timed out. (read timeout=10)")
        _r, meta = js.fetch_target(_target(), ALL_NEW, scrape=_scraper(raises=ReadTimeout(msg)))
        assert meta["verdict"] == js.PROXY_ERROR,             "a ten-second network blip is not a scraper that needs fixing"

    def test_a_raised_failure_and_a_logged_failure_agree(self):
        """The two paths must not be able to drift apart again -- that drift IS the bug."""
        class Boom(Exception):
            pass
        for wording in ("Read timed out. (read timeout=10)",
                        "Max retries exceeded: unable to connect to proxy",
                        "Failed to perform, curl: (28) Could not connect to server",
                        "NameResolutionError: failed to resolve host"):
            _r, raised = js.fetch_target(_target(), ALL_NEW,
                                         scrape=_scraper(raises=Boom(wording)))
            _r2, logged = js.fetch_target(_target(), ALL_NEW,
                                          scrape=_scraper(rows=[], log=wording))
            assert raised["verdict"] == logged["verdict"] == js.PROXY_ERROR,                 f"raised={raised['verdict']} logged={logged['verdict']} for {wording!r}"

    def test_a_millisecond_count_is_not_a_403(self):
        """The refusal codes used to be bare substrings, so curl's "after 21403 ms" made a
        plain timeout look like a refusal -- and a refusal is the one verdict that must NOT be
        retried soon. Word-bounded now (guardrail #3)."""
        class Boom(Exception):
            pass
        msg = ("Failed to connect to asc1.proxi.es port 2197 after 21403 ms: "
               "Could not connect to server.")
        _r, meta = js.fetch_target(_target(), ALL_NEW, scrape=_scraper(raises=Boom(msg)))
        assert meta["verdict"] == js.PROXY_ERROR
        assert js.is_block("429 too many requests"), "a real code still reads as a refusal"
        assert not js.is_block("connected after 4290 ms")


class TestSeenCacheGate:
    def test_known_rows_are_not_rebuilt(self):
        rows, meta = js.fetch_target(_target(), NONE_NEW,
                                     scrape=_scraper(rows=[_row(i) for i in range(4)]))
        assert rows == [] and meta["rows_seen"] == 4 and meta["new_rows"] == 0

    def test_only_new_rows_are_emitted(self):
        rows, meta = js.fetch_target(_target(), lambda hs: {hs[0]},
                                     scrape=_scraper(rows=[_row(i) for i in range(3)]))
        assert len(rows) == 1 and meta["new_rows"] == 1

    def test_the_cache_key_is_the_pipeline_job_id(self):
        seen = {}
        js.fetch_target(_target(), lambda hs: seen.setdefault("h", list(hs)) or set(hs),
                        scrape=_scraper(rows=[_row(1)]))
        assert seen["h"] == [js._job_id("https://indeed.com/j1")]

    def test_duplicate_urls_in_one_response_collapse(self):
        rows, _m = js.fetch_target(_target(), ALL_NEW,
                                   scrape=_scraper(rows=[_row(1), _row(1)]))
        assert len(rows) == 1


class TestRowMapping:
    def _one(self, **kw):
        rows, _m = js.fetch_target(_target(), ALL_NEW, scrape=_scraper(rows=[_row(1, **kw)]))
        return rows[0]

    def test_core_fields(self):
        r = self._one()
        assert r["title"] == "Backend Engineer 1" and r["company"] == "Acme"
        assert r["src"] == "indeed" and r["url_hash"] == js._job_id(r["url"])

    def test_source_tag_records_the_query(self):
        assert self._one()["source_tag"] == "jobspy:indeed:India"

    def test_description_is_truncated(self):
        """Whole JDs used to run through the classifier and the scam regex for every row."""
        assert len(self._one(description="x" * 5000)["extra"]) == 400

    def test_rows_without_a_url_or_title_are_dropped(self):
        rows, _m = js.fetch_target(
            _target(), ALL_NEW,
            scrape=_scraper(rows=[_row(1), _row(2, job_url=""), _row(3, title="")]))
        assert len(rows) == 1

    def test_nan_cells_become_empty_not_the_string_nan(self):
        assert self._one(company=float("nan"))["company"] == ""


class TestDates:
    @pytest.mark.parametrize("junk", [None, "", "not a date", float("nan")])
    def test_unparseable_stays_none_never_now(self, junk):
        assert js._pub(junk) is None

    def test_iso_string_parses_to_utc(self):
        from datetime import timezone
        assert js._pub("2026-08-01").tzinfo == timezone.utc


class TestSearchMatrix:
    def test_naukri_is_actually_reachable(self):
        """It was in SITE_SOURCE and in the docstring but never in the site list, so it could
        never run -- even with proxies configured."""
        assert "naukri" in js.DEFAULT_SITES
        assert any(s["kind"] == "naukri" for s in js.seed_specs())

    def test_indeed_needs_no_proxy_and_the_others_do(self):
        assert js.needs_proxy("indeed") is False
        assert js.needs_proxy("linkedin") is True and js.needs_proxy("naukri") is True

    @pytest.mark.parametrize("site", ["indeed", "linkedin"])
    def test_shallow_boards_get_the_full_location_list(self, site):
        """Coverage is set by the product requirement, not by a guess about the phone.

        An earlier version gave the proxied boards a shorter list sized to assumed capacity.
        That was backwards twice: LinkedIn and Naukri are where 70-80% of Indian companies post,
        and pre-shrinking the matrix guarantees the real capacity is never learned. The RATE
        adapts now (see the throttle), never the coverage.
        """
        assert js.locations_for(site) == js.DEFAULT_LOCATIONS

    def test_naukri_needs_only_the_country_query(self):
        """The exception, and it is coverage-NEUTRAL rather than a capacity cut.

        The city split buys DEPTH on a board that returns few rows per query. Naukri returns 100
        and pages by freshness, so its country feed is a strict superset: measured over 3 terms
        x 6 cities in a 6h window, the India-wide feed already contained 217 of 217 of every
        city's fresh jobs. Keeping the 11 extra queries per term would re-fetch jobs we have --
        and 1,752 + 1,752 proxied targets does not fit a 3h sweep at any budget the phones can
        serve, while 1,752 + 147 does.
        """
        assert js.locations_for("naukri") == ["India"]
        naukri = [s for s in js.seed_specs() if s["kind"] == "naukri"]
        assert len(naukri) == len(js.terms_for("naukri")) + 1      # + the department sweep

    @pytest.mark.parametrize("site", ["indeed", "linkedin", "naukri"])
    def test_every_site_holds_the_same_freshness_floor(self, site):
        """The proxied boards matter MORE than Indeed, so they do not get a slower floor."""
        assert js.floor_tier_for(site) == "fast"

    def test_depth_is_per_site_because_it_costs_differently(self):
        """Measured 2026-08-05, "software engineer" @ India:

            indeed    20 rows 1.5s | 50 rows 1.4s | 100 rows 1.6s   FLAT
            linkedin  20 rows 6.5s | 50 rows 28s  | 100 rows 55s    LINEAR (~0.55s/row)

        Indeed reads a GraphQL endpoint that returns a page at a time, so depth is free there
        and the old global 20 was discarding 80% of the answer for no saving. LinkedIn pages 10
        at a time over separate requests, so the same number would blow the tick budget.
        """
        assert js.results_for("indeed") == 100
        assert js.results_for("linkedin") <= 30
        assert js.results_for("indeed") > js.results_for("linkedin")

    def test_an_unknown_site_falls_back_to_the_config_default(self):
        from src.config import Config
        assert js.results_for("glassdoor") == Config.JOBSPY_RESULTS_PER_QUERY

    def test_linkedin_depth_fits_the_tick(self):
        """At ~0.55s/row the configured depth has to leave room for a whole tick's worth of
        proxied calls, or the wall-clock guard truncates the budget every time."""
        from src.config import Config as C
        per_call = js.results_for("linkedin") * 0.55
        usable = C.JOBSPY_TICK_MINUTES * 60 * 0.75
        assert per_call * 2 <= usable, "at least two proxied calls must fit in a tick"

    def test_the_matrix_is_wider_than_one_term_per_category(self):
        """Measured coverage: city queries were 80-93% marginal and terms 57-100%, so the old
        eight-term matrix was sampling a small corner."""
        assert len(js.CATEGORY_TERMS) > 8

    def test_slugs_round_trip(self):
        for term, loc in [("software engineer", "India"), ("ui ux designer", "Pune, India")]:
            assert js._split_slug(js.make_slug(term, loc)) == (term, loc)

    def test_no_duplicate_targets(self):
        ids = [(s["kind"], s["slug"]) for s in js.seed_specs()]
        assert len(ids) == len(set(ids))

    def test_the_configured_ceiling_can_reach_the_freshness_target(self):
        """At FULL throttle the budget must be able to sweep the matrix inside the freshness
        target. The throttle may hold it lower until the phones prove they can take it -- that
        is the point -- but the ceiling has to be high enough to be worth discovering."""
        from src.config import Config
        ticks_per_day = 24 * 60 / Config.JOBSPY_TICK_MINUTES
        specs = js.seed_specs()
        prox = [s for s in specs if js.needs_proxy(s["kind"])]
        free = [s for s in specs if not js.needs_proxy(s["kind"])]
        # a 3h sweep or better on each half
        assert len(free) * (24 / 3) <= Config.JOBSPY_MAX_TARGETS_PER_TICK * ticks_per_day
        assert len(prox) * (24 / 3) <= Config.JOBSPY_PROXIED_PER_TICK * ticks_per_day


class TestIndeedGivesNoCity:
    """Measured over 2,879 live Indeed jobs on 2026-08-05: **96.9% carry no city at all** --
    the location field is just "KA, IN". Only 0.9% resolved to a city.

    That is close to useless for this product, because subscribers pick cities, not states. We
    do know something Indeed did not say: which city we asked about. Indeed's default search
    radius is 50 miles, so attributing a "Bengaluru, India" result to Bengaluru is much closer to
    the truth than "Karnataka".
    """

    def test_the_queried_city_is_restored(self):
        assert js._city_from_query("KA, IN", "Bengaluru, India") == "Bengaluru, India"
        assert js._city_from_query("TG, IN", "Hyderabad, India") == "Hyderabad, India"

    def test_a_countrywide_query_adds_no_city(self):
        """The "India" query says nothing about where the job is, so inventing a city would be
        a guess rather than a recovery."""
        assert js._city_from_query("KA, IN", "India") == "KA, IN"

    def test_a_different_state_keeps_its_own(self):
        """A Bengaluru search that returns a Tamil Nadu job really is in Tamil Nadu."""
        assert js._city_from_query("TN, IN", "Bengaluru, India") == "TN, IN"

    def test_a_real_location_is_never_overwritten(self):
        for raw in ["Bengaluru, KA, IN", "Remote", "Pune, Maharashtra", "Mumbai, MH, IN"]:
            assert js._city_from_query(raw, "Bengaluru, India") == raw

    def test_the_restored_value_survives_normalisation(self):
        from src.pipeline.normalize import normalize_location
        assert normalize_location(js._city_from_query("KA, IN", "Bengaluru, India")) == "Bangalore"
        assert normalize_location(js._city_from_query("KA, IN", "India")) == "Karnataka"


class TestExperienceComesFromTheWholeDescription:
    """Indeed publishes NO structured experience field -- measured, `experience_range` and
    `job_level` were empty on 2,879 of 2,879 jobs. Title alone covered 35.8%; title plus the
    full JD covers 60.5%.

    Reading it before truncation is the whole point: only 7.7% of the gap sits inside the first
    400 characters, because the requirement is almost always in a Qualifications section.
    """

    def _row(self, desc):
        rows, _m = js.fetch_target(_target(), ALL_NEW,
                                   scrape=_scraper(rows=[_row(1, description=desc)]))
        return rows[0]

    def test_experience_is_read_from_beyond_the_truncation(self):
        desc = ("x" * 900) + " Qualifications: 5-8 years of relevant experience required."
        assert self._row(desc)["experience"] is not None

    def test_the_stored_extra_is_still_truncated(self):
        desc = ("x" * 900) + " Qualifications: 5-8 years of relevant experience required."
        assert len(self._row(desc)["extra"]) == 400

    def test_no_description_is_not_an_error(self):
        assert self._row("")["experience"] is None


class TestTheBudgetCanSustainTheTierItPromises:
    """A target that produces is promoted to `hot` (1h). If the per-tick budget cannot serve
    every target at that cadence, the promotion is a lie: the queue marks a target `hot` and
    then serves it every 1.5h anyway.

    Measured: at 12 Indeed targets per tick the queue was 47% oversubscribed against an all-hot
    workload. Indeed costs ~1.6s a call at any depth, so the fix is simply to buy the headroom --
    18 calls is 29s of a 120s tick.
    """

    def _hours(self, tier):
        from src.registry import listing_tiers
        return listing_tiers._DEFAULT_HOURS[tier]

    def test_indeed_can_sustain_the_hot_tier(self):
        from src.config import Config
        n = len([s for s in js.seed_specs() if not js.needs_proxy(s["kind"])])
        capacity = Config.JOBSPY_MAX_TARGETS_PER_TICK * (60 / Config.JOBSPY_TICK_MINUTES)
        assert n / self._hours("hot") <= capacity, (
            f"{n} Indeed targets at the hot tier need {n / self._hours('hot'):.0f} polls/hour "
            f"but the budget allows {capacity:.0f}")

    def test_indeeds_tick_still_fits_its_wall_clock(self):
        """Buying queue headroom must not overrun the tick. Indeed is ~1.6s per call."""
        from src.config import Config
        spent = Config.JOBSPY_MAX_TARGETS_PER_TICK * 1.6
        usable = Config.JOBSPY_TICK_MINUTES * 60 * 0.75
        assert spent <= usable * 0.6, "leave most of the tick for the proxied boards"
