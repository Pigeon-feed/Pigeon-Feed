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

from src.sources import niche


# --------------------------------------------------------------------------- helpers

class _Resp:
    def __init__(self, payload=None, text="", status=200):
        self._payload = payload
        self.text = text
        self.status_code = status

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

    def test_falls_back_to_updated_at_when_approved_missing(self):
        row = _unstop_row(1)
        row.pop("approved_date")
        s = _Session([("unstop.com", _unstop_page([row]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert rows[0]["published"] == "2026-07-29T00:38:24+05:30"

    def test_internships_are_entry_level(self):
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1)]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "internships"), all_new)
        assert rows[0]["exp"] == "Entry-level"

    def test_wfh_maps_to_remote(self):
        row = _unstop_row(1, jobDetail={"type": "wfh", "locations": []})
        s = _Session([("unstop.com", _unstop_page([row]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert rows[0]["location"] == "Remote"

    def test_extra_carries_workfunction_and_skills(self):
        row = _unstop_row(1, workfunction=[{"name": "AI Engineering"}],
                          required_skills=[{"skill": "PyTorch"}])
        s = _Session([("unstop.com", _unstop_page([row]))])
        rows, _d, _m = niche.fetch_target(s, _target("unstop", "jobs"), all_new)
        assert "AI Engineering" in rows[0]["extra"] and "PyTorch" in rows[0]["extra"]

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
    d = {"headline": f"Python Developer {i}", "publicUrl": f"https://cutshort.io/job/x-{i}",
         "companyDetails": {"name": "Acme"}, "locations": ["Bangalore"],
         "expRange": {"min": 2}, "allSkills": ["Python", "Django"]}
    d.update(kw)
    return d


class TestCutshortTarget:
    def test_listing_rows_are_deferred_not_emitted(self):
        """Cutshort's listing carries no date at all, and a job with no date can never pass the
        delivery gate. It is held unresolved rather than ingested, because `add_jobs` upserts
        with `$setOnInsert` -- a document written with a null date would keep that null forever,
        so a date resolved on a later tick could never reach Mongo."""
        s = _Session([("cutshort.io", _Resp(text=_cutshort_html([_cs_job(1)])))])
        rows, deferred, meta = niche.fetch_target(
            s, _target("cutshort", "skill", "python"), all_new)
        assert rows == [], "nothing is emitted until the date is known"
        assert len(deferred) == 1 and meta["new_rows"] == 1
        h, url, payload = deferred[0]
        assert h == niche._job_id(url)
        assert json.loads(payload)["company"] == "Acme", "the parsed row travels with it"

    def test_a_skill_slug_never_spawns_a_page_two(self):
        """?page=N does not paginate on Cutshort -- SSR always renders page 1."""
        s = _Session([("cutshort.io",
                       _Resp(text=_cutshort_html([_cs_job(i) for i in range(50)])))])
        _r, _d, meta = niche.fetch_target(s, _target("cutshort", "skill", "python"), all_new)
        assert meta["full_slate"] is False

    def test_zero_min_experience_is_entry_level(self):
        s = _Session([("cutshort.io",
                       _Resp(text=_cutshort_html([_cs_job(1, expRange={"min": 0})])))])
        _r, deferred, _m = niche.fetch_target(s, _target("cutshort", "skill", "python"), all_new)
        assert json.loads(deferred[0][2])["exp"] == "Entry-level"

    def test_transport_failure_is_not_exhaustion(self):
        s = _Session([("cutshort.io", None)])
        _r, _d, meta = niche.fetch_target(s, _target("cutshort", "skill", "python"), all_new)
        assert meta["ok"] is False and meta["exhausted"] is False


class TestCutshortDateResolution:
    def _pending(self, n=2):
        return [{"url_hash": niche._job_id(f"https://cutshort.io/job/x-{i}"),
                 "url": f"https://cutshort.io/job/x-{i}", "first_seen": 0,
                 "payload": json.dumps({"title": f"Dev {i}", "company": "Acme",
                                        "url": f"https://cutshort.io/job/x-{i}",
                                        "location": "Bangalore", "src": "cutshort"})}
                for i in range(n)]

    def test_date_comes_from_json_ld_and_completes_the_row(self):
        s = _Session([("cutshort.io", _Resp(text='{"datePosted":"2026-07-29"}'))])
        with patch("src.registry.listings.get_unresolved", return_value=self._pending(1)):
            rows, resolved = niche.resolve_cutshort_dates(s, 5, pace=False)
        assert len(rows) == 1 and len(resolved) == 1
        assert rows[0]["published"].year == 2026
        assert rows[0]["company"] == "Acme", "carried through from the listing payload"

    def test_budget_is_passed_to_the_queue(self):
        s = _Session([("cutshort.io", _Resp(text='{"datePosted":"2026-07-29"}'))])
        with patch("src.registry.listings.get_unresolved",
                   return_value=self._pending(2)) as g:
            niche.resolve_cutshort_dates(s, 2, pace=False)
        assert g.call_args[0][1] == 2

    def test_a_failed_detail_leaves_it_unresolved_for_retry(self):
        """Never write a job off as undated because of one bad GET -- it is retried on a later
        tick instead."""
        s = _Session([("cutshort.io", _Resp(text="<html>no date here</html>"))])
        with patch("src.registry.listings.get_unresolved", return_value=self._pending(1)):
            rows, resolved = niche.resolve_cutshort_dates(s, 5, pace=False)
        assert rows == [] and resolved == []


# --------------------------------------------------------------------------- internshala

class TestInternshalaTarget:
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
            assert ("cutshort", "skill", sk) in got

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

    def test_cutshort_depth_is_one_page(self):
        assert niche.max_pages_for("cutshort", "skill") == 1
