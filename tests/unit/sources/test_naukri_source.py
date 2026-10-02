"""Our own Naukri client — the token, parsing, verdicts, paging and the freshness cutoff.

Driven from a REAL saved Naukri response (`fixtures/naukri_*.json`, captured 2026-08-08), for
the same reason the LinkedIn tests are: the point of this module is that python-jobspy's request
stopped being accepted, and a test built from a payload we invented would sail straight past the
day Naukri changes its field names.
"""
import base64
import json
import pathlib
from datetime import datetime, timedelta, timezone

import pytest

from src.config import Config
from src.sources import naukri as nk
from src.sources.jobspy import BLOCKED, BROKEN, EMPTY, OK, PROXY_ERROR, make_slug

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
SEARCH_JSON = (FIXTURES / "naukri_search.json").read_text(encoding="utf-8")
EMPTY_JSON = (FIXTURES / "naukri_empty.json").read_text(encoding="utf-8")
REFUSAL_JSON = (FIXTURES / "naukri_406.json").read_text(encoding="utf-8")

PAYLOAD = json.loads(SEARCH_JSON)
ROWS = PAYLOAD["jobDetails"]

# The fixture was captured at a known moment; pin "now" to it so age-based assertions are
# stable forever instead of decaying into "everything is too old" next week.
FIXTURE_NOW = datetime.fromtimestamp(max(r["createdDate"] for r in ROWS) / 1000,
                                     tz=timezone.utc) + timedelta(minutes=5)


def keep_all(hashes):
    return set(hashes)


def http_returning(*responses):
    """A fake transport. Each call pops the next (status, body); the last one repeats."""
    calls = []
    seq = list(responses)

    def get(url, params=None, page_key="srp"):
        calls.append({"url": url, "params": params, "page_key": page_key})
        return seq[min(len(calls) - 1, len(seq) - 1)]
    get.calls = calls
    return get


# ---------------------------------------------------------------- the token

class TestNkparam:
    """The one header that turns a 406 into a 200."""

    def test_is_base64_of_a_64_byte_ciphertext(self):
        # 512-bit RSA -> 64 bytes -> 88 base64 chars. The browser's token is the same shape.
        tok = nk.mint_nkparam()
        assert len(tok) == 88
        assert len(base64.b64decode(tok)) == 64

    def test_two_mints_of_the_same_instant_differ(self):
        """PKCS#1 v1.5 padding is randomised, and per-request minting depends on it.

        A captured token was measured dying ~4 minutes after it was minted -- Naukri tracks the
        ciphertext. If two mints ever produced the same bytes, every request in a tick would
        share one expiry and the source would die mid-sweep.
        """
        assert nk.mint_nkparam(now_ms=1786184280117) != nk.mint_nkparam(now_ms=1786184280117)

    def test_page_key_and_timestamp_are_accepted_without_error(self):
        assert len(nk.mint_nkparam(page_key="080826012390")) == 88
        assert len(nk.mint_nkparam(now_ms=0)) == 88

    def test_every_request_carries_a_fresh_token(self):
        """Minting must happen per call, not once per session."""
        seen = []

        class FakeSession:
            def get(self, url, params=None, headers=None, timeout=None):
                seen.append(headers["nkparam"])
                return type("R", (), {"status_code": 200, "text": EMPTY_JSON})()

            def close(self):
                pass

        http = nk._default_http(FakeSession(), 30)
        http("u")
        http("u")
        assert len(set(seen)) == 2, "the same token was reused across requests"

    def test_required_headers_are_present(self):
        """Omitting appid/systemid returns a 400 naming them; nkparam is the actual gate."""
        captured = {}

        class FakeSession:
            def get(self, url, params=None, headers=None, timeout=None):
                captured.update(headers)
                return type("R", (), {"status_code": 200, "text": EMPTY_JSON})()

        nk._default_http(FakeSession(), 30)("u")
        assert captured["appid"] == "109"
        assert captured["systemid"] == "Naukri"
        assert captured["nkparam"]


# ---------------------------------------------------------------- parsing

class TestParsing:
    def test_reads_the_real_fixture(self):
        row = nk._row(ROWS[0], "India")
        assert row["title"] == "Lead Engineer- Python"
        assert row["company"] == "Experion"
        assert row["url"].startswith("https://www.naukri.com/job-listings-")
        assert row["src"] == "naukri"

    def test_published_is_exact_not_relative(self):
        """The raw created/refreshed clock preserves exact epoch milliseconds."""
        when, label = nk._published(ROWS[0])
        assert when is not None and when.tzinfo is timezone.utc
        assert when == datetime.fromtimestamp(ROWS[0]["createdDate"] / 1000, tz=timezone.utc)
        assert label == ROWS[0]["footerPlaceholderLabel"]

    def test_every_fixture_row_has_a_date(self):
        """LinkedIn loses the date on ~98% of fresh jobs. Naukri must lose none."""
        assert all(nk._published(r)[0] is not None for r in ROWS)

    def test_refreshed_old_job_uses_created_date_as_source_activity(self):
        raw = dict(ROWS[0], jobId="141125032257",
                   createdDate=datetime(2026, 8, 8, 10, tzinfo=timezone.utc).timestamp() * 1000)
        published, refreshed = nk._publication_clocks(raw)
        assert published == datetime(2026, 8, 8, 10, tzinfo=timezone.utc)
        assert refreshed is None

    def test_same_day_id_keeps_the_precise_created_timestamp(self):
        raw = dict(ROWS[0], jobId="080826012390",
                   createdDate=datetime(2026, 8, 8, 10, tzinfo=timezone.utc).timestamp() * 1000)
        published, refreshed = nk._publication_clocks(raw)
        assert published == datetime(2026, 8, 8, 10, tzinfo=timezone.utc)
        assert refreshed is None

    def test_id_prefix_is_opaque_and_never_used_as_a_clock(self):
        raw = dict(ROWS[0], jobId="not-a-date-but-stable",
                   createdDate=datetime(2026, 8, 8, 10, tzinfo=timezone.utc).timestamp() * 1000)
        row = nk._row(raw, "India")
        assert row["published"] == datetime(2026, 8, 8, 10, tzinfo=timezone.utc)
        assert row["source_activity_version"] == str(int(raw["createdDate"]))
        assert row["source_posted_value"] == raw["createdDate"]
        assert row["publication_precision"] == "exact"

    def test_observation_hash_uses_id_and_activity_not_mutable_url(self):
        base = {"id": "stable-id", "url": "https://naukri.example/old",
                "source_activity_version": "1000"}
        assert nk._observation_hash(base) == nk._observation_hash(
            dict(base, url="https://naukri.example/new"))
        assert nk._observation_hash(base) != nk._observation_hash(
            dict(base, source_activity_version="2000"))

    def test_missing_created_date_is_none_not_a_guess(self):
        when, label = nk._published({"footerPlaceholderLabel": "3 Days Ago"})
        assert when is None
        assert label == "3 Days Ago", "the raw label is still worth keeping"

    def test_seconds_epoch_is_not_read_as_millis(self):
        when, _ = nk._published({"createdDate": 1786184280})
        assert when is not None and when.year == 2026

    def test_experience_prefers_the_structured_text(self):
        assert nk._experience({"experienceText": "6-11 Yrs"}) == "6-11 Yrs"

    def test_experience_falls_back_to_the_numeric_pair(self):
        assert nk._experience({"minimumExperience": "2", "maximumExperience": "5"}) == "2-5 Yrs"
        assert nk._experience({"minimumExperience": "0", "maximumExperience": "3"}) == "0-3 Yrs"

    def test_experience_is_present_on_every_fixture_row(self):
        """The whole reason Naukri needs no second request."""
        assert all(nk._experience(r) for r in ROWS)

    def test_description_is_stripped_of_html(self):
        row = nk._row(ROWS[0], "India")
        assert "<p>" not in row["extra"] and "<br" not in row["extra"]
        assert row["extra"], "the JD ships inline; losing it would cost the experience fallback"
        assert len(row["extra"]) <= 400

    def test_entities_are_unescaped(self):
        assert nk._clean("<p>R&amp;D &amp; QA</p>") == "R&D & QA"

    def test_location_comes_from_the_placeholder(self):
        row = nk._row(ROWS[0], "India")
        assert row["location"] and row["location"] != "India"

    def test_row_without_url_or_title_is_dropped(self):
        assert nk._row({"title": "x", "jdURL": ""}, "India") is None
        assert nk._row({"title": "", "jdURL": "/job-listings-a-1"}, "India") is None

    def test_query_string_is_stripped_from_the_url(self):
        row = nk._row({"title": "t", "jdURL": "/job-listings-a-1?src=x", "jobId": "1"}, "India")
        assert row["url"] == "https://www.naukri.com/job-listings-a-1"

    def test_nothing_is_ever_owed_a_detail_request(self):
        """Naukri has no second stage; detail_pending must never be True."""
        assert all(nk._row(r, "India")["detail_pending"] is False for r in ROWS)


# ---------------------------------------------------------------- query building

class TestQuery:
    def test_keyword_target_sends_a_keyword(self):
        pairs = dict(nk._params("python developer", "India", 1))
        assert pairs["keyword"] == "python developer"
        assert pairs["seoKey"] == "python-developer-jobs"
        assert pairs["sort"] == "f"
        assert "functionAreaIdGid" not in pairs

    def test_department_target_sends_repeated_filters(self):
        """Comma-joining returns a 400; repeating the key is what the site itself does."""
        pairs = nk._params("dept:tech", "India", 1)
        gids = [v for k, v in pairs if k == "functionAreaIdGid"]
        assert sorted(gids) == sorted(nk.DEPARTMENTS)
        assert not any(k == "keyword" for k, _ in pairs)

    def test_department_target_can_name_one_department(self):
        pairs = nk._params("dept:5", "India", 1)
        assert [v for k, v in pairs if k == "functionAreaIdGid"] == [5]

    def test_india_is_not_sent_as_a_city_filter(self):
        assert "location" not in dict(nk._params("x", "India", 1))

    def test_city_is_slugified(self):
        assert dict(nk._params("x", "Bengaluru, India", 1))["location"] == "bengaluru"
        assert dict(nk._params("x", "Delhi, India", 1))["location"] == "delhi"

    def test_page_size_is_the_server_maximum(self):
        """150 returns a 400 naming the threshold, so 100 is a limit and not a preference."""
        assert dict(nk._params("x", "India", 1))["noOfResults"] == 100
        assert nk.PAGE_SIZE == 100

    def test_department_prefix_is_recognised(self):
        assert nk.is_department_target("dept:tech")
        assert not nk.is_department_target("python developer")


# ---------------------------------------------------------------- verdicts

class TestVerdicts:
    def test_200_is_not_a_refusal(self):
        assert nk._verdict_for_status(200) is None

    def test_406_is_blocked_not_broken(self):
        """The measurement behind this is in _verdict_for_status, and it nearly went the other
        way: 406 is an IP being throttled, and BROKEN would raise a false scraper-broken alert."""
        assert nk._verdict_for_status(406) == BLOCKED

    @pytest.mark.parametrize("status", [403, 429, 503, 500, 502])
    def test_refusals_and_server_errors_are_blocked(self, status):
        assert nk._verdict_for_status(status) == BLOCKED

    @pytest.mark.parametrize("status", [400, 404, 418])
    def test_a_changed_shape_is_broken(self, status):
        assert nk._verdict_for_status(status) == BROKEN

    def test_a_refusal_returns_no_rows(self):
        rows, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                     http=http_returning((406, REFUSAL_JSON)))
        assert rows == []
        assert meta["verdict"] == BLOCKED
        assert "406" in meta["blocked_reason"]

    def test_the_406_reason_says_where_to_look(self):
        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                  http=http_returning((406, REFUSAL_JSON)))
        assert "nkparam" in meta["blocked_reason"]
        assert "every proxy" in meta["blocked_reason"]

    def test_a_genuinely_empty_answer_is_empty_not_broken(self):
        rows, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                     http=http_returning((200, EMPTY_JSON)))
        assert rows == []
        assert meta["verdict"] == EMPTY

    def test_non_json_in_a_200_is_broken(self):
        """A login wall or an edge error page must never read as 'no new jobs'."""
        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                  http=http_returning((200, "<html>Access Denied</html>")))
        assert meta["verdict"] == BROKEN
        assert "non-JSON" in meta["blocked_reason"]

    def test_a_missing_jobdetails_key_is_broken(self):
        """Field renamed = our parser is wrong. It must not look like a quiet day."""
        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                  http=http_returning((200, '{"noOfJobs": 42}')))
        assert meta["verdict"] == BROKEN
        assert "jobDetails" in meta["blocked_reason"]

    def test_transport_failure_is_proxy_error_not_broken(self):
        """A dead phone is not a broken parser. Getting this wrong benches nothing and alerts."""
        def boom(url, params=None, page_key="srp"):
            raise nk.TransportError("Timeout: Failed to perform, curl: (28) Failed to connect")

        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all, http=boom)
        assert meta["verdict"] == PROXY_ERROR

    def test_an_unexpected_exception_is_broken(self):
        def boom(url, params=None, page_key="srp"):
            raise KeyError("jobDetails")

        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all, http=boom)
        assert meta["verdict"] == BROKEN


# ---------------------------------------------------------------- fetching

class TestFetch:
    def test_happy_path_returns_parsed_rows(self):
        rows, meta = nk.fetch_target({"slug": make_slug("python developer", "India")}, keep_all,
                                     http=http_returning((200, SEARCH_JSON)),
                                     hours=0, now=FIXTURE_NOW)
        assert meta["verdict"] == OK
        assert len(rows) == len(ROWS)
        assert meta["rows_seen"] == len(ROWS)
        assert meta["new_rows"] == len(ROWS)

    def test_no_detail_requests_are_ever_made(self):
        """The counter exists for the shared meta contract; this source must never spend one."""
        http = http_returning((200, SEARCH_JSON))
        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all, http=http,
                                  hours=0, now=FIXTURE_NOW, detail_budget=20)
        assert meta["detail_calls"] == 0
        assert all("/jobapi/v3/search" in c["url"] for c in http.calls)

    def test_the_seen_cache_filters_rows(self):
        rows, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                     http=http_returning((200, SEARCH_JSON)),
                                     hours=0, now=FIXTURE_NOW)
        assert meta["new_rows"] == len(rows)

        rows2, meta2 = nk.fetch_target({"slug": make_slug("x", "India")}, lambda h: set(),
                                       http=http_returning((200, SEARCH_JSON)),
                                       hours=0, now=FIXTURE_NOW)
        assert rows2 == []
        assert meta2["rows_seen"] == len(ROWS), "seen rows were still LOOKED at"
        assert meta2["new_rows"] == 0
        assert meta2["verdict"] == OK, "nothing new is not the same as nothing there"

    def test_changed_activity_version_passes_local_cache_exactly_once(self):
        seen = set()

        def only_new(hashes):
            fresh = set(hashes) - seen
            seen.update(fresh)
            return fresh

        first_body = json.dumps({"jobDetails": [ROWS[0]]})
        changed = dict(ROWS[0], createdDate=ROWS[0]["createdDate"] + 60_000,
                       jdURL="/edited-display-url")
        second_body = json.dumps({"jobDetails": [changed]})
        target = {"slug": make_slug("x", "India")}

        first, _ = nk.fetch_target(target, only_new, http=http_returning((200, first_body)),
                                   hours=0, now=FIXTURE_NOW)
        repeat, _ = nk.fetch_target(target, only_new, http=http_returning((200, first_body)),
                                    hours=0, now=FIXTURE_NOW)
        refreshed, _ = nk.fetch_target(target, only_new,
                                       http=http_returning((200, second_body)),
                                       hours=0, now=FIXTURE_NOW)
        refreshed_repeat, _ = nk.fetch_target(target, only_new,
                                              http=http_returning((200, second_body)),
                                              hours=0, now=FIXTURE_NOW)

        assert len(first) == 1
        assert repeat == []
        assert len(refreshed) == 1
        assert refreshed[0]["id"] == first[0]["id"]
        assert refreshed_repeat == []

    def test_freshness_cutoff_drops_old_rows(self):
        """Naukri's own `days` parameter does not filter -- days=1 returned the identical total
        as no filter -- so the cutoff is ours, computed from the exact timestamp."""
        old = datetime.now(timezone.utc) + timedelta(days=400)
        rows, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                     http=http_returning((200, SEARCH_JSON)),
                                     hours=6, now=old)
        assert rows == []
        assert meta["verdict"] == EMPTY

    def test_freshness_cutoff_stops_paging(self):
        """Rows are newest-first, so the first old row means every later page is older too."""
        http = http_returning((200, SEARCH_JSON))
        nk.fetch_target({"slug": make_slug("x", "India")}, keep_all, http=http,
                        hours=6, now=datetime.now(timezone.utc) + timedelta(days=400))
        assert len(http.calls) == 1, "kept paging past the freshness window"

    def test_a_short_page_ends_the_walk(self):
        http = http_returning((200, SEARCH_JSON))
        nk.fetch_target({"slug": make_slug("x", "India")}, keep_all, http=http,
                        hours=0, results=500, now=FIXTURE_NOW)
        assert len(http.calls) == 1, "a page shorter than PAGE_SIZE means the feed is exhausted"

    def test_duplicate_job_ids_are_not_counted_twice(self):
        doubled = json.dumps({"jobDetails": ROWS + ROWS})
        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                  http=http_returning((200, doubled)),
                                  hours=0, now=FIXTURE_NOW)
        assert meta["rows_seen"] == len(ROWS)

    def test_failover_is_recorded_not_inferred(self):
        """Naukri substitutes broader results for a narrow query and says so. The rows are real
        jobs and are kept -- but any marginal-yield number from this target is meaningless."""
        body = json.dumps({"failover": True, "jobDetails": ROWS})
        rows, meta = nk.fetch_target({"slug": make_slug("zzqq", "India")}, keep_all,
                                     http=http_returning((200, body)),
                                     hours=0, now=FIXTURE_NOW)
        assert meta.get("failover") is True
        assert rows, "failover rows are real jobs and are re-classified from their own titles"

    def test_no_failover_flag_when_absent(self):
        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                  http=http_returning((200, SEARCH_JSON)),
                                  hours=0, now=FIXTURE_NOW)
        assert "failover" not in meta

    def test_results_cap_is_honoured(self):
        _, meta = nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                                  http=http_returning((200, SEARCH_JSON)),
                                  hours=0, results=3, now=FIXTURE_NOW)
        assert meta["rows_seen"] == 3

    def test_department_target_reaches_the_wire(self):
        http = http_returning((200, SEARCH_JSON))
        nk.fetch_target({"slug": make_slug("dept:tech", "India")}, keep_all, http=http,
                        hours=0, now=FIXTURE_NOW)
        gids = [v for k, v in http.calls[0]["params"] if k == "functionAreaIdGid"]
        assert sorted(gids) == sorted(nk.DEPARTMENTS)

    def test_all_department_discovery_does_not_stop_on_one_promoted_old_row(self):
        newest = max(r["createdDate"] for r in ROWS)
        fresh = dict(ROWS[0], createdDate=newest, jobId="fresh-1", jdURL="/fresh-1")
        old = dict(ROWS[0], createdDate=newest - 48 * 3.6e6,
                   jobId="old-promoted", jdURL="/old-promoted")
        second = dict(ROWS[0], createdDate=newest, jobId="fresh-2", jdURL="/fresh-2")
        first_page = json.dumps({"jobDetails": [old, fresh] + [dict(fresh, jobId=f"x{i}",
                                                                    jdURL=f"/x{i}")
                                                              for i in range(98)]})
        second_page = json.dumps({"jobDetails": [second]})
        http = http_returning((200, first_page), (200, second_page))
        rows, meta = nk.fetch_target({"slug": make_slug("dept:all", "India")}, keep_all,
                                     http=http, hours=6, results=101,
                                     now=datetime.fromtimestamp(newest / 1000,
                                                                tz=timezone.utc))
        assert len(http.calls) == 2
        assert any(r["id"] == "fresh-2" for r in rows)
        assert meta["pages"] == 2

    def test_rows_carry_the_source_tag_for_the_location(self):
        rows, _ = nk.fetch_target({"slug": make_slug("x", "Pune, India")}, keep_all,
                                  http=http_returning((200, SEARCH_JSON)),
                                  hours=0, now=FIXTURE_NOW)
        assert rows[0]["source_tag"] == "naukri:Pune, India"


# ---------------------------------------------------------------- wiring

class TestWiring:
    def test_the_tier_dispatches_naukri_to_this_module(self):
        from src.sources.jobspy import native_fetcher_for
        assert native_fetcher_for("naukri") is nk.fetch_target

    def test_there_is_no_jobspy_fallback(self):
        """jobspy's Naukri path is not a degraded version of this one; it returns zero rows."""
        from src.sources.jobspy import native_fetcher_for
        Config.NAUKRI_NATIVE_CLIENT = False        # a flag that must not exist / must not matter
        assert native_fetcher_for("naukri") is nk.fetch_target

    def test_seeding_includes_department_targets(self):
        from src.sources.jobspy import seed_specs
        slugs = [s["slug"] for s in seed_specs(sites=["naukri"])]
        assert {s.split("|", 1)[0] for s in slugs if s.startswith("dept:")} == {
            f"dept:{department_id}" for department_id in nk.ALL_DEPARTMENTS
        }

    def test_other_sites_get_no_department_targets(self):
        from src.sources.jobspy import seed_specs
        for site in ("indeed", "linkedin"):
            assert not any("dept:" in s["slug"] for s in seed_specs(sites=[site]))

    def test_naukri_asks_for_a_full_page(self):
        from src.sources.jobspy import results_for
        assert results_for("naukri") == 100

    def test_naukri_keeps_the_established_matrix_and_uses_site_specific_probes(self):
        from src.sources.jobspy import terms_for
        from src.sources.query_vocabulary import SITE_ROLE_PROBES
        established = set(terms_for("naukri")) - set(SITE_ROLE_PROBES["naukri"])
        assert established <= set(terms_for("linkedin"))
        assert set(SITE_ROLE_PROBES["naukri"]) <= set(terms_for("naukri"))
        assert terms_for("naukri") != terms_for("linkedin"), "queries are site-specific"


def test_scan_mode_fetches_exactly_one_naukri_page():
    http = http_returning((200, SEARCH_JSON), (200, SEARCH_JSON))
    target = {"kind": "naukri", "slug": make_slug("dept:all", "India"),
              "_scan_continuation": {"page": 1, "cursor": None, "offset": 0,
                                     "old_page_streak": 0}}
    _rows, meta = nk.fetch_target(target, keep_all, http=http, results=300,
                                  hours=10_000, now=FIXTURE_NOW)
    assert meta["pages"] == 1 and len(http.calls) == 1
    assert meta["next_continuation"] is None
    assert meta["terminal_reason"] == "short_page"


# ---------------------------------------------------------------- listing archive hook
def test_every_row_is_archived_even_when_the_feed_keeps_none(archive_spool):
    """The real fixture page, with a seen-cache that knows every row: the feed emits nothing,
    the archive still gets each row exactly as Naukri sent it."""
    rows, meta = nk.fetch_target({"slug": make_slug("x", "India")}, lambda hashes: set(),
                                 http=http_returning((200, SEARCH_JSON)), now=FIXTURE_NOW)
    assert rows == []
    stored = archive_spool.rows()
    assert {row["item"]["jobId"] for row in stored} == {row["jobId"] for row in ROWS}
    by_id = {row["jobId"]: row for row in ROWS}
    assert all(row["item"] == by_id[row["item"]["jobId"]] for row in stored)
    assert stored[0]["source"] == "naukri.com" and stored[0]["board"] == "x|India"
    nk.fetch_target({"slug": make_slug("x", "India")}, keep_all,
                    http=http_returning((200, SEARCH_JSON)), now=FIXTURE_NOW)
    assert len(archive_spool.rows()) == len(stored)                 # the same page: nothing new
