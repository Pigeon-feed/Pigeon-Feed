"""Niche fetchers: the seen-cache gate, date truth, page discovery, and card parsing.

The load-bearing rules under test:
  * the cache is consulted BETWEEN cheap URL extraction and expensive field extraction
  * a page we could not REACH is never mistaken for the end of a listing
  * `published` is a real datetime or None -- never a now() guess
  * each Internshala field is read from its OWN element (the comma-union selector bug)
  * an unsorted listing may never decay below the freshness tier
"""
import json
from datetime import datetime, timezone

import pytest
from unittest.mock import patch

from src.config import Config
from src.sources import niche


# --------------------------------------------------------------------------- helpers

class _Resp:
    def __init__(self, payload=None, text="", status=200, url=""):
        self._payload = payload
        self.text = text
        self.status_code = status
        # The FINAL url after redirects. Load-bearing for Cutshort: a delisted job is answered
        # with a 200 from a different path, and that path is the only reliable tell.
        self.url = url

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _Session:
    """Serves canned responses by URL substring. `None` = transport failure."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, timeout=None, **kw):
        self.calls.append(url)
        for frag, resp in self.routes:
            if frag in url:
                if resp is None:
                    raise ConnectionError("down")
                return resp(url) if callable(resp) else resp
        raise ConnectionError("unrouted")


def _unstop_page(rows, last_page=1):
    return _Resp({"data": {"data": rows, "last_page": last_page, "total": len(rows)}})


def _unstop_row(i=1, **kw):
    d = {"id": i, "title": f"Backend Engineer {i}", "seo_url": f"https://unstop.com/jobs/x-{i}",
         "organisation": {"name": "Acme"}, "jobDetail": {"locations": ["Bangalore"]},
         "approved_date": "2026-07-29 00:38:24 GMT+0530",
         "updated_at": "2026-07-29T00:38:24+05:30"}
    d.update(kw)
    return d


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(niche.time, "sleep", lambda *_a, **_k: None)


_CARD = """
<div class="individual_internship">
  <div class="company">
    <h3 class="job-internship-name"><a class="job-title-href" href="/job/detail/x-{i}">{title}</a></h3>
    <p class="company-name">{company}</p>
  </div>
  <div class="detail-row-1">
    <div class="row-1-item locations"><span class="icon ic-16-map-pin"></span><span>{loc}</span></div>
    <div class="row-1-item"><span class="icon ic-16-money"></span><span>2,00,000</span></div>
    <div class="row-1-item"><span class="icon ic-16-briefcase"></span><span>{exp}</span></div>
  </div>
  <div class="detail-row-2">{posted}</div>
  <div class="job_skills"><span class="job_skill">{skills}</span></div>
  <div class="about_job">We launched this product 2 weeks ago and now need help.</div>
</div>
"""

_CARD_NO_EXP_CHIP = _CARD.replace(
    '<div class="row-1-item"><span class="icon ic-16-briefcase"></span><span>{exp}</span></div>', "")


def _cards(n=1, title="Full Stack Developer", company="Infoware", loc="Ahmedabad",
           exp="1 year(s)", posted="Few hours agoFresher  Job", skills="Python Django"):
    return "<html>" + "".join(
        _CARD.format(i=i, title=title, company=company, loc=loc, exp=exp,
                     posted=posted, skills=skills) for i in range(n)) + "</html>"


def _target(source, kind, slug="", page=1):
    return {"id": f"{source}:{kind}:{slug}:{page}", "source": source, "kind": kind,
            "slug": slug, "page": page, "poll_tier": "fast", "floor_tier": "fast"}


def all_new(hashes):
    """Cache says: nothing here has been processed before."""
    return set(hashes)


def none_new(hashes):
    """Cache says: everything here is already known."""
    return set()


# --------------------------------------------------------------------------- date parsing

class TestPubIsRealDateOrNone:
    def test_unstop_gmt_offset_stamp(self):
        assert niche._pub("2026-07-29 00:38:24 GMT+0530") == \
            datetime(2026, 7, 28, 19, 8, 24, tzinfo=timezone.utc)

    def test_iso_with_zulu(self):
        assert niche._pub("2026-07-29T10:00:00Z") == datetime(2026, 7, 29, 10, 0, tzinfo=timezone.utc)

    def test_naive_is_assumed_utc_not_local(self):
        assert niche._pub("2026-07-29T10:00:00").tzinfo == timezone.utc

    def test_relative_phrase(self):
        assert niche._pub("3 days ago") is not None

    @pytest.mark.parametrize("junk", ["", None, "not a date", "soon"])
    def test_unparseable_stays_none_never_now(self, junk):
        assert niche._pub(junk) is None


# --------------------------------------------------------------------------- the seen-cache gate

class TestSeenCacheGate:
    """The cache is consulted BETWEEN the cheap URL extraction and the expensive field
    extraction. That ordering is the whole optimization: a page whose listings are all known
    costs ~3 ms instead of ~116 ms, and produces no pipeline work and no Atlas writes."""

    def test_known_listings_produce_no_rows(self):
        s = _Session([("internshala.com", _Resp(text=_cards(5)))])
        rows, deferred, meta = niche.fetch_target(
            s, _target("internshala", "jobs", "it-jobs"), none_new)
        assert rows == [] and deferred == []
        assert meta["rows_seen"] == 5, "the page was still read..."
        assert meta["new_rows"] == 0, "...but nothing was new, so nothing was parsed"

    def test_known_internshala_page_constructs_no_dom(self):
        s = _Session([("internshala.com", _Resp(text=_cards(5)))])
        with patch("src.sources.niche._internshala_dom_cards",
                   side_effect=AssertionError("DOM constructed")):
            rows, deferred, meta = niche.fetch_target(
                s, _target("internshala", "jobs", "it-jobs"), none_new)
        assert rows == [] and deferred == [] and meta["rows_seen"] == 5

    def test_new_internshala_rows_construct_one_dom(self):
        s = _Session([("internshala.com", _Resp(text=_cards(4)))])
        with patch("src.sources.niche._internshala_dom_cards",
                   wraps=niche._internshala_dom_cards) as dom:
            rows, _deferred, _meta = niche.fetch_target(
                s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert len(rows) == 4 and dom.call_count == 1

    def test_ambiguous_raw_scan_falls_back_to_the_full_parser(self):
        broken = '<div class="individual_internship"><div>missing close'
        s = _Session([("internshala.com", _Resp(text=broken))])
        with patch("src.sources.niche._internshala_dom_cards",
                   wraps=niche._internshala_dom_cards) as dom:
            niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), none_new)
        assert dom.call_count == 1

    def test_raw_scan_preserves_card_order_and_absolute_urls(self):
        assert niche._internshala_scan_urls(_cards(3)) == [
            f"https://internshala.com/job/detail/x-{index}" for index in range(3)
        ]

    def test_only_new_listings_are_parsed(self):
        s = _Session([("internshala.com", _Resp(text=_cards(4)))])
        rows, _d, meta = niche.fetch_target(
            s, _target("internshala", "jobs", "it-jobs"), lambda hs: {hs[0]})
        assert len(rows) == 1 and meta["rows_seen"] == 4 and meta["new_rows"] == 1

    def test_filter_is_given_the_same_hash_the_pipeline_uses(self):
        """The cache key must be md5(url) -- the identical id the pipeline writes as Mongo's
        `_id` -- or the two stores would disagree about what "already have it" means."""
        captured = {}

        def spy(hashes):
            captured["hashes"] = list(hashes)
            return set(hashes)

        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), spy)
        assert captured["hashes"] == [niche._job_id("https://internshala.com/job/detail/x-0")]

    def test_unparseable_card_is_left_unseen_for_a_later_retry(self):
        broken = '<div class="individual_internship"><a class="job-title-href" href="/j/1"></a></div>'
        s = _Session([("internshala.com", _Resp(text="<html>" + broken + "</html>"))])
        rows, _d, meta = niche.fetch_target(
            s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert rows == [], "no title -> no row"
        assert meta["new_rows"] == 1, "counted as new, but emitted nothing -> stays uncached"

    def test_rows_carry_the_hash_so_the_adapter_can_cache_them(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        rows, _d, _m = niche.fetch_target(
            s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert rows[0]["url_hash"] == niche._job_id(rows[0]["url"])


# --------------------------------------------------------------------------- unstop

class TestUnstopTarget:
    def test_page_size_stays_at_30_until_a29_equivalence_gate(self, monkeypatch):
        monkeypatch.setattr(Config, "NICHE_UNSTOP_PAGE_SIZE", 30, raising=False)
        s = _Session([("per_page=30", _unstop_page([]))])
        niche._unstop_page(s, "jobs", 1)

    def test_page_size_100_is_an_explicit_post_gate_setting(self, monkeypatch):
        monkeypatch.setattr(Config, "NICHE_UNSTOP_PAGE_SIZE", 100, raising=False)
        s = _Session([("per_page=100", _unstop_page([]))])
        niche._unstop_page(s, "jobs", 1)

    def test_rows_are_mapped(self):
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1)], last_page=3))])
        rows, _d, meta = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert meta["ok"] and len(rows) == 1
        assert rows[0]["company"] == "Acme" and rows[0]["location"] == "Bangalore"

    def test_prefers_approved_date_over_updated_at(self):
        """`updated_at` is a last-MODIFIED stamp any employer edit bumps -- measured >24h ahead
        of the true go-live date on 28% of rows, which would launder stale postings through the
        24h freshness gate."""
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1)]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert rows[0]["published"] == "2026-07-29 00:38:24 GMT+0530"

    def test_an_edit_cannot_replace_a_missing_publication_date(self):
        row = _unstop_row(1)
        row.pop("approved_date")
        s = _Session([("unstop.com", _unstop_page([row]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert rows[0]["published"] is None
        assert rows[0]["publication_precision"] == "unknown"
        assert rows[0]["source_refreshed_at"] is not None

    def test_a_posting_date_is_an_approved_fallback(self):
        row = _unstop_row(1, approved_date=None, posting_date="2026-07-29")
        s = _Session([("unstop.com", _unstop_page([row]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert rows[0]["publication_precision"] == "day"
        assert rows[0]["publication_provenance"] == "unstop.posting_date"

    def test_internships_are_entry_level(self):
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1)]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "internships"), all_new)
        assert rows[0]["exp"] == "Entry-level"

    def test_wfh_maps_to_remote(self):
        row = _unstop_row(1, jobDetail={"type": "wfh", "locations": []})
        s = _Session([("unstop.com", _unstop_page([row]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert rows[0]["location"] == "Remote"

    def test_extra_keeps_workfunction_but_never_required_skill_tags(self):
        row = _unstop_row(1, workfunction=[{"name": "AI Engineering"}],
                          required_skills=[{"skill": "PyTorch"}])
        s = _Session([("unstop.com", _unstop_page([row]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert rows[0]["extra"] == "AI Engineering"
        assert "PyTorch" not in rows[0]["extra"]

    def test_malformed_rows_are_skipped_not_fatal(self):
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1), "junk", None]))])
        rows, _d, meta = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert meta["ok"] and len(rows) == 1

    def test_transport_failure_is_not_exhaustion(self):
        """A page we could not REACH must never look like the end of the listing -- that is how
        a single timeout used to silently truncate a whole source."""
        s = _Session([("unstop.com", None)])
        rows, _d, meta = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert rows == [] and meta["ok"] is False and meta["exhausted"] is False

    def test_empty_answer_is_exhaustion_not_failure(self):
        s = _Session([("unstop.com", _unstop_page([]))])
        _r, _d, meta = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert meta["ok"] is True and meta["exhausted"] is True

    def test_last_page_ends_discovery(self):
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1)], last_page=1))])
        _r, _d, meta = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert meta["full_slate"] is False, "page 1 of 1 must not spawn a page 2"

    def test_more_pages_available_keeps_discovering(self):
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1)], last_page=9))])
        _r, _d, meta = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert meta["full_slate"] is True


# --------------------------------------------------------------------------- cutshort

def _cutshort_html(jobs):
    return '<script id="__NEXT_DATA__">' + \
        json.dumps({"props": {"pageProps": {"jobs": jobs}}}) + "</script>"


def _cs_job(i=1, **kw):
    created = int(datetime.now(timezone.utc).timestamp())
    d = {"_id": f"{created:08x}{i:016x}",
         "headline": f"Python Developer {i}", "publicUrl": f"https://cutshort.io/job/x-{i}",
         "companyDetails": {"name": "Acme"}, "locations": ["Bangalore"],
         "expRange": {"min": 2}, "allSkills": ["Python", "Django"],
         "jobFactSummary": {"postedDate": datetime.now(timezone.utc).isoformat()},
         "sanitizedComment": "Build and operate Python APIs."}
    d.update(kw)
    return d


class TestCutshortTarget:
    def test_blank_skill_is_the_generic_jobs_feed(self):
        s = _Session([("cutshort.io", _Resp(payload={"jobs": []}))])
        niche.fetch_target(s, _target("cutshort", "skill", ""), all_new)
        assert "/backend-api/webpage/jobs/startup-jobs?page=1" in s.calls[-1]

    def test_listing_json_emits_complete_two_clock_row(self):
        s = _Session([("cutshort.io", _Resp(payload={"jobs": [_cs_job(1)]}))])
        rows, deferred, meta = niche.fetch_target(
            s, _target("cutshort", "skill", "python"), all_new)
        assert deferred == [] and len(rows) == 1 and meta["new_rows"] == 1
        assert rows[0]["source_created_at"] is not None
        assert rows[0]["source_refreshed_at"] is not None
        assert rows[0]["role_evidence_source"] == "cutshort_listing_json"

    def test_skill_tags_never_enter_extra_or_role_evidence(self):
        row = _cs_job(1, allSkills=["UI Design", "UX Design"],
                      sanitizedComment="Responsibilities: Build Android services.")
        s = _Session([("cutshort.io", _Resp(payload={"jobs": [row]}))])
        rows, _deferred, _meta = niche.fetch_target(
            s, _target("cutshort", "skill", "design"), all_new)
        assert rows[0]["extra"] == ""
        assert rows[0]["role_evidence_raw"] == "Responsibilities: Build Android services."

    def test_a_full_fresh_json_page_continues(self):
        s = _Session([("cutshort.io",
                       _Resp(payload={"jobs": [_cs_job(i) for i in range(50)]}))])
        _r, _d, meta = niche.fetch_target(s, _target("cutshort", "skill", "python"), all_new)
        assert meta["full_slate"] is True

    def test_zero_min_experience_is_entry_level(self):
        s = _Session([("cutshort.io",
                       _Resp(payload={"jobs": [_cs_job(1, expRange={"min": 0})]}))])
        rows, deferred, _m = niche.fetch_target(s, _target("cutshort", "skill", "python"), all_new)
        assert deferred == [] and rows[0]["exp"] == "Entry-level"

    def test_transport_failure_is_not_exhaustion(self):
        s = _Session([("cutshort.io", None)])
        _r, _d, meta = niche.fetch_target(s, _target("cutshort", "skill", "python"), all_new)
        assert meta["ok"] is False and meta["exhausted"] is False

    def test_catalog_target_400_is_a_failure_not_healthy_exhaustion(self):
        s = _Session([("cutshort.io", _Resp(status=400))])
        _r, _d, meta = niche.fetch_target(
            s, _target("cutshort", "skill", "python"), all_new)
        assert meta["ok"] is False and meta["exhausted"] is False
        assert meta["outcome"] == "terminal_400"


class TestCutshortDateResolution:
    def _pending(self, n=2, attempts=0):
        return [{"url_hash": niche._job_id(f"https://cutshort.io/job/x-{i}"),
                 "url": f"https://cutshort.io/job/x-{i}", "first_seen": 0, "attempts": attempts,
                 "payload": json.dumps({"title": f"Dev {i}", "company": "Acme",
                                        "url": f"https://cutshort.io/job/x-{i}",
                                        "location": "Bangalore", "src": "cutshort"})}
                for i in range(n)]

    def _run(self, resp, pending, budget=5):
        """Run the resolver with the queue stubbed; returns (rows, resolved, calls)."""
        s = _Session([("cutshort.io", resp)])
        calls = {}
        with patch("src.registry.listings.get_unresolved", return_value=pending), \
             patch("src.registry.listings.retire_unresolved",
                   side_effect=lambda h, reason="": calls.setdefault("retired", list(h))), \
             patch("src.registry.listings.note_resolve_failure",
                   side_effect=lambda h: calls.setdefault("retry", list(h))), \
             patch("src.registry.listings.seen_stats", return_value={"total": 0, "unresolved": 0}):
            rows, resolved = niche.resolve_cutshort_dates(s, budget, pace=False)
        return rows, resolved, calls

    def test_date_comes_from_json_ld_and_completes_the_row(self):
        rows, resolved, _c = self._run(
            _Resp(text='{"datePosted":"2026-07-29"}', url="https://cutshort.io/job/x-0"),
            self._pending(1))
        assert len(rows) == 1 and len(resolved) == 1
        assert rows[0]["published"].year == 2026
        assert rows[0]["company"] == "Acme", "carried through from the listing payload"

    def test_budget_is_passed_to_the_queue(self):
        s = _Session([("cutshort.io", _Resp(text='{"datePosted":"2026-07-29"}'))])
        with patch("src.registry.listings.get_unresolved", return_value=[]) as g:
            niche.resolve_cutshort_dates(s, 2, pace=False)
        assert g.call_args[0][1] == 2

    def test_a_failed_detail_leaves_it_unresolved_for_retry(self):
        """Never write a job off as undated because of one bad GET -- it is retried later."""
        rows, resolved, calls = self._run(
            _Resp(text="<html>no date here</html>", url="https://cutshort.io/job/x-0"),
            self._pending(1))
        assert rows == [] and resolved == []
        assert calls.get("retry") and not calls.get("retired")

    def test_a_delisted_job_is_retired_not_retried(self):
        """Cutshort does NOT 404 a delisted job. It redirects /job/<id> to a /jobs/<category>
        LISTING page and answers 200 with valid HTML that has no JobPosting block. Retrying that
        can never succeed, and because the queue was ordered oldest-first these rows sat at the
        head and consumed the entire per-tick budget forever -- so no new job was ever dated."""
        rows, _r, calls = self._run(
            _Resp(text="<html>50+ Backend Developer Jobs in Mumbai</html>",
                  url="https://cutshort.io/jobs/backend-developer-jobs-in-mumbai"),
            self._pending(1))
        assert rows == []
        assert calls.get("retired"), "a delisted job must leave the queue"
        assert not calls.get("retry")

    def test_a_row_out_of_attempts_is_retired(self):
        """Any other permanent failure has to end too, or it crowds out live work."""
        rows, _r, calls = self._run(
            _Resp(text="<html>no date</html>", url="https://cutshort.io/job/x-0"),
            self._pending(1, attempts=2))       # LISTING_MAX_RESOLVE_ATTEMPTS defaults to 3
        assert rows == [] and calls.get("retired") and not calls.get("retry")

    def test_a_transport_failure_is_retryable_not_fatal(self):
        rows, _r, calls = self._run(None, self._pending(1))
        assert rows == [] and calls.get("retry") and not calls.get("retired")

    def test_resolution_does_not_mark_resolved_itself(self):
        """That happens in the adapter's commit(), after the pipeline accepted the row --
        otherwise a failed ingest would drop the job from the queue without ever writing it."""
        with patch("src.registry.listings.mark_resolved") as mr:
            self._run(_Resp(text='{"datePosted":"2026-07-29"}',
                            url="https://cutshort.io/job/x-0"), self._pending(1))
        mr.assert_not_called()


# --------------------------------------------------------------------------- internshala

class TestInternshalaTarget:
    def test_about_job_is_evidence_and_skill_chips_are_not_collected(self):
        page = _cards(1, skills="UI Design UX Design").replace(
            "We launched this product 2 weeks ago and now need help.",
            "Responsibilities: Build Android services and maintain release pipelines.",
        )
        s = _Session([("internshala.com", _Resp(text=page))])
        rows, _d, _m = niche.fetch_target(
            s, _target("internshala", "jobs", "information-technology-jobs"), all_new)
        assert rows[0]["extra"] == ""
        assert "Build Android services" in rows[0]["role_evidence_raw"]
        assert rows[0]["role_evidence_source"] == "internshala_about_job"

    def test_company_is_not_glued_to_the_title(self):
        """`.company-name, .company` returned the first DOM-order match of the UNION -- the
        outer `.company` container -- producing 'Full Stack DeveloperInfoware' for every card."""
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        rows, _d, _m = niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert rows[0]["company"] == "Infoware" and rows[0]["title"] == "Full Stack Developer"

    def test_location_is_the_locations_row_only(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        rows, _d, _m = niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert rows[0]["location"] == "Ahmedabad"

    def test_posted_date_comes_from_its_own_row_not_the_description(self):
        """The card body says 'launched 2 weeks ago'; a whole-card regex used to match that."""
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        rows, _d, _m = niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert rows[0]["published"] == "Few hours ago"

    def test_no_experience_required_becomes_entry_level(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1, exp="No experience required")))])
        rows, _d, _m = niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert rows[0]["exp"] == "Entry-level"

    def test_relative_url_is_absolutised(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        rows, _d, _m = niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert rows[0]["url"] == "https://internshala.com/job/detail/x-0"

    def test_full_slate_continues_short_slate_ends(self):
        s = _Session([("internshala.com", _Resp(text=_cards(40)))])
        _r, _d, meta = niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert meta["full_slate"] is True
        s = _Session([("internshala.com", _Resp(text=_cards(3)))])
        _r, _d, meta = niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert meta["full_slate"] is False

    def test_internships_tree_pins_entry_level_and_job_type(self):
        """/internships/ renders NO briefcase chip, so the card carries no experience at all --
        and a null experience is scored NEUTRAL by the bot for every user, which would put an
        unpaid internship in front of an eight-year engineer. The tree is the signal."""
        html = "<html>" + _CARD_NO_EXP_CHIP.format(
            i=0, title="Android App Development", company="AppVersal", loc="Noida",
            posted="3 days ago", skills="Kotlin") + "</html>"
        s = _Session([("internshala.com", _Resp(text=html))])
        rows, _d, _m = niche.fetch_target(
            s, _target("internshala", "internships", "java-internship"), all_new)
        assert rows[0]["exp"] == "Entry-level" and rows[0]["job_type"] == "Internship"

    def test_jobs_tree_does_not_claim_to_be_an_internship(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        rows, _d, _m = niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert rows[0]["job_type"] is None and rows[0]["exp"] == "1 year(s)"

    def test_the_right_url_is_built_per_tree_and_page(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        niche.fetch_target(
            s, _target("internshala", "internships", "java-internship", page=3), all_new)
        assert s.calls[-1] == "https://internshala.com/internships/java-internship/page-3/"

    def test_page_one_has_no_page_segment(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        niche.fetch_target(s, _target("internshala", "jobs", "it-jobs", page=1), all_new)
        assert s.calls[-1] == "https://internshala.com/jobs/it-jobs/"

    def test_blank_slug_is_the_generic_country_feed_without_a_double_slash(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        niche.fetch_target(s, _target("internshala", "jobs", "", page=2), all_new)
        assert s.calls[-1] == "https://internshala.com/jobs/page-2/"


# --------------------------------------------------------------------------- seeding / policy

class TestSeedingAndOrdering:
    def test_seed_covers_every_slug_list(self):
        got = {(s["source"], s["kind"], s["slug"]) for s in niche.seed_specs()}
        assert ("unstop", "jobs", "") in got and ("unstop", "internships", "") in got
        for c in niche.INTERNSHALA_CATS:
            assert ("internshala", "jobs", c) in got
        for c in niche.INTERNSHALA_INTERNSHIP_CATS:
            assert ("internshala", "internships", c) in got
        for sk in niche.CUTSHORT_SKILLS:
            canonical = niche.CUTSHORT_CANONICAL_REPLACEMENTS.get(sk, sk)
            assert (("cutshort", "skill", canonical) in got or
                    ("cutshort", "skill", f"{canonical}-jobs") in got)

    def test_seed_starts_at_page_one_only(self):
        assert all(s["page"] == 1 for s in niche.seed_specs()), \
            "depth is discovered from a full slate, never hardcoded"

    def test_unordered_sources_never_decay_below_fast(self):
        """New jobs land on ANY page of an unsorted index, so every page has to keep sweeping
        at the freshness target. Letting them decay would break the 1-2h goal outright."""
        for source, kind in [("unstop", "jobs"), ("unstop", "internships"),
                             ("internshala", "jobs"), ("cutshort", "skill")]:
            assert niche.floor_tier_for(source, kind, 1) == "fast"
            assert niche.floor_tier_for(source, kind, 40) == "fast"

    def test_ordered_source_lets_its_deep_pages_go_to_the_floor(self):
        assert niche.floor_tier_for("internshala", "internships", 1) == "fast"
        assert niche.floor_tier_for("internshala", "internships", 9) == "floor"

    def test_only_internshala_internships_is_marked_recency_ordered(self):
        assert niche.is_recency_ordered("internshala", "internships") is True
        assert niche.is_recency_ordered("internshala", "jobs") is False
        assert niche.is_recency_ordered("unstop", "jobs") is False

    def test_cutshort_json_has_a_bounded_pagination_rail(self):
        assert niche.max_pages_for("cutshort", "skill") == 80

    def test_cutshort_catalog_reader_requires_and_returns_the_complete_official_index(self):
        broad = list(niche.CUTSHORT_BROAD_SLUGS)

        def response(url):
            page = int(url.split("page=")[1].split("&")[0])
            values = broad + [f"family-{i}-jobs" for i in range(18)]
            rows = [{"slug": value} for value in values[(page - 1) * 18:page * 18]]
            return _Resp({"data": rows, "pageCount": 2})

        session = _Session([("backend-api/webpage/jobs", response)])
        slugs, fingerprint = niche.fetch_cutshort_catalog(
            session, page_size=18, minimum=18)
        assert len(slugs) == 36 and len(session.calls) == 2
        assert all(slug.endswith("-jobs") for slug in slugs)
        assert len(fingerprint) == 64

    def test_cutshort_catalog_accepts_the_official_mainlink_field(self):
        payload = {"rows": [
            {"mainlink": "https://cutshort.io/jobs/python-jobs?ref=catalog"},
            {"mainlink": "/jobs/legal-jobs/"},
        ]}
        assert set(niche._cutshort_catalog_rows(payload)) == {"python-jobs", "legal-jobs"}

    def test_cutshort_seed_filters_residuals_to_last_known_good_catalog(self):
        catalog = list(niche.CUTSHORT_BROAD_SLUGS) + ["python-jobs"]
        rows = [row for row in niche.seed_specs(cutshort_catalog=catalog)
                if row["source"] == "cutshort"]
        assert {row["slug"] for row in rows if row["query_kind"] == "broad_backbone"} == \
            set(niche.CUTSHORT_BROAD_SLUGS)
        assert {row["slug"] for row in rows if row["query_kind"] == "residual_control"} == \
            {"python"}


class TestNoFallbackSlugsAreShipped:
    """Internshala answers an UNKNOWN slug with a generic all-jobs listing instead of a 404, so
    a bogus slug looks like it works while quietly pulling in the whole non-tech corpus. Every
    slug must be diffed against a nonsense-slug control before it is added."""

    @pytest.mark.parametrize("bad", ["it-jobs", "testing-jobs", "database-jobs"])
    def test_known_fallback_job_slugs_are_absent(self, bad):
        """`it-jobs` was shipped and was exactly this trap. 9 of its first 12 results matched
        the nonsense control and its top result was "Sales Associate" — it is not a category at
        all. It had grown to 100 pages, a third of the whole queue, converting at 1.8%. The real
        one is `information-technology-jobs`."""
        assert bad not in niche.INTERNSHALA_CATS

    @pytest.mark.parametrize("bad", ["testing-internship", "database-internship",
                                     "it-internship"])
    def test_known_fallback_internship_slugs_are_absent(self, bad):
        assert bad not in niche.INTERNSHALA_INTERNSHIP_CATS

    def test_the_real_it_category_is_used(self):
        assert "information-technology-jobs" in niche.INTERNSHALA_CATS

    def test_the_categories_you_asked_about_are_covered(self):
        """AI, ML and DevOps have their own Internshala categories. Relying on a single broad
        slug to surface them does not work."""
        for slug in ("devops-jobs", "machine-learning-jobs", "artificial-intelligence-jobs",
                     "cloud-computing-jobs", "cyber-security-jobs"):
            assert slug in niche.INTERNSHALA_CATS

    def test_slug_lists_have_no_duplicates(self):
        for name in ("INTERNSHALA_CATS", "INTERNSHALA_INTERNSHIP_CATS", "CUTSHORT_SKILLS"):
            lst = getattr(niche, name)
            assert len(lst) == len(set(lst)), f"{name} has a duplicate"


# --------------------------------------------------------------------------- listing archive hook
class TestEveryItemIsArchived:
    def test_unstop_items_the_seen_cache_already_knows(self, archive_spool):
        vendor = [_unstop_row(1), _unstop_row(2)]
        s = _Session([("unstop.com", _unstop_page(vendor))])
        rows, _deferred, _meta = niche.fetch_target(s, _target("unstop", "jobs"), none_new)
        assert rows == []
        stored = archive_spool.rows()
        assert [row["item"] for row in stored] == vendor
        assert stored[0]["source"] == "unstop.com" and stored[0]["board"] == "unstop:jobs"

    def test_internshala_cards_are_stored_once_by_their_link(self, archive_spool):
        s = _Session([("internshala.com", _Resp(text=_cards(5)))])
        niche.fetch_target(s, _target("internshala", "jobs", "it-jobs"), none_new)
        stored = archive_spool.rows()
        assert [row["item"]["url"] for row in stored] == [
            f"https://internshala.com/job/detail/x-{i}" for i in range(5)]
        assert stored[0]["item"]["company"] == "Infoware"
        assert stored[0]["source"] == "internshala.com"

    def test_a_known_internshala_page_is_not_parsed_for_the_archive(self, archive_spool):
        """Field extraction is the costly half of an HTML page (115 ms against 3 ms for the
        links). The archive must not bring that cost back on every sweep of a known page."""
        s = _Session([("internshala.com", _Resp(text=_cards(5)))])
        target = _target("internshala", "jobs", "it-jobs")
        niche.fetch_target(s, target, none_new)
        with patch("src.sources.niche._internshala_card") as parse:
            niche.fetch_target(s, target, none_new)
        parse.assert_not_called()
        assert len(archive_spool.rows()) == 5

    def test_a_new_card_is_parsed_once_for_both_the_archive_and_the_feed(self, archive_spool):
        s = _Session([("internshala.com", _Resp(text=_cards(3)))])
        with patch("src.sources.niche._internshala_card",
                   wraps=niche._internshala_card) as parse:
            rows, _deferred, _meta = niche.fetch_target(
                s, _target("internshala", "jobs", "it-jobs"), all_new)
        assert len(rows) == 3 and parse.call_count == 3
