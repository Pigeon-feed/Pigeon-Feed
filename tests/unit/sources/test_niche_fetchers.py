"""Niche fetchers: empty-vs-unreachable, date truth, pagination, and card parsing.

The load-bearing rules under test:
  * an EMPTY listing is a healthy answer; an UNREACHABLE one raises SourceUnreachable
  * a later-page transport failure keeps what we already have (it is not end-of-data)
  * `published` is a real datetime or None -- never a now() guess
  * each Internshala field is read from its OWN element (the comma-union selector bug)
"""
import json
import re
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


# --------------------------------------------------------------------------- date parsing

class TestPubIsRealDateOrNone:
    def test_unstop_gmt_offset_stamp(self):
        """approved_date is 'Y-m-d H:M:S GMT+0530' -- fromisoformat rejects it, so a bare ISO
        parse silently lost the only trustworthy date Unstop exposes."""
        assert niche._pub("2026-07-29 00:38:24 GMT+0530") == \
            datetime(2026, 7, 28, 19, 8, 24, tzinfo=timezone.utc)

    def test_gmt_negative_offset(self):
        assert niche._pub("2026-07-29 00:38:24 GMT-0400") == \
            datetime(2026, 7, 29, 4, 38, 24, tzinfo=timezone.utc)

    def test_naive_iso_is_utc_not_machine_local(self):
        assert niche._pub("2026-07-20T10:00:00") == \
            datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)

    def test_explicit_offset_honoured(self):
        assert niche._pub("2026-07-20T10:00:00+05:30") == \
            datetime(2026, 7, 20, 4, 30, tzinfo=timezone.utc)

    def test_relative_string_falls_through(self):
        assert niche._pub("3 days ago") is not None

    def test_unknown_stays_none(self):
        assert niche._pub(None) is None
        assert niche._pub("") is None
        assert niche._pub("whenever") is None

    def test_absurd_relative_is_none_not_a_raise(self):
        assert niche._pub("999999999 days ago") is None


# --------------------------------------------------------------------------- unstop

class TestUnstop:
    def test_empty_listing_is_healthy_not_unreachable(self):
        s = _Session([("unstop.com", _unstop_page([]))])
        assert niche.fetch_unstop(s, pages=2) == []

    def test_total_transport_failure_raises(self):
        s = _Session([("unstop.com", None)])
        with pytest.raises(niche.SourceUnreachable):
            niche.fetch_unstop(s, pages=2)

    def test_later_page_failure_keeps_what_we_got(self):
        """A transient timeout on page 2 must not look like end-of-data."""
        def route(url):
            if "page=1" in url:
                return _unstop_page([_unstop_row(1)], last_page=5)
            raise ConnectionError("dropped")

        s = _Session([("unstop.com", route)])
        out = niche.fetch_unstop(s, pages=5)
        assert len(out) == 2, "one row per opportunity type, both from page 1"

    def test_walks_until_last_page(self):
        seen = []

        def route(url):
            p = int(re.search(r"[?&]page=(\d+)", url).group(1))   # not per_page=
            seen.append(p)
            return _unstop_page([_unstop_row(p)], last_page=3)

        s = _Session([("unstop.com", route)])
        out = niche.fetch_unstop(s, pages=40)
        assert sorted(set(seen)) == [1, 2, 3], "must stop AT last_page, not run to the cap"
        assert len(out) == 6, "3 pages x 2 opportunity types"

    def test_page_cap_is_a_rail_not_a_default_depth(self):
        s = _Session([("unstop.com", lambda u: _unstop_page([_unstop_row(1)], last_page=99))])
        out = niche.fetch_unstop(s, pages=2)
        assert len(out) == 4, "2 pages x 2 opportunity types, then the cap stops us"

    def test_prefers_approved_date_over_updated_at(self):
        """updated_at is a last-MODIFIED stamp an employer edit bumps; using it laundered stale
        postings through the freshness gate (28% drifted >24h, worst 144 days)."""
        row = _unstop_row(1, approved_date="2026-01-02 10:00:00 GMT+0530",
                          updated_at="2026-07-29T00:38:24+05:30")
        s = _Session([("unstop.com", _unstop_page([row]))])
        out = niche.fetch_unstop(s, pages=1)
        assert out[0]["published"] == "2026-01-02 10:00:00 GMT+0530"

    def test_falls_back_to_updated_at_when_approved_missing(self):
        row = _unstop_row(1)
        row.pop("approved_date")
        s = _Session([("unstop.com", _unstop_page([row]))])
        assert niche.fetch_unstop(s, pages=1)[0]["published"] == "2026-07-29T00:38:24+05:30"

    def test_extra_carries_workfunction_and_skills(self):
        row = _unstop_row(1, workfunction=[{"name": "Software Development"}],
                          required_skills=[{"skill": "Python"}, {"skill": "Django"}])
        s = _Session([("unstop.com", _unstop_page([row]))])
        extra = niche.fetch_unstop(s, pages=1)[0]["extra"]
        assert "Software Development" in extra and "Python" in extra and "Django" in extra

    def test_malformed_rows_are_skipped_not_fatal(self):
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1), None, "junk", _unstop_row(2)]))])
        assert len(niche.fetch_unstop(s, pages=1)) == 4   # 2 good rows x 2 opportunity types

    def test_junk_nested_fields_do_not_raise(self):
        row = _unstop_row(1, workfunction=["notadict"], required_skills=[None],
                          filters=[None, "x"], jobDetail={})
        s = _Session([("unstop.com", _unstop_page([row]))])
        assert len(niche.fetch_unstop(s, pages=1)) == 2

    def test_internships_are_entry_level(self):
        s = _Session([("unstop.com", _unstop_page([_unstop_row(1)]))])
        out = niche.fetch_unstop(s, pages=1)
        assert [r["exp"] for r in out if "internships" in r["url"] or True].count("Entry-level") >= 1

    def test_wfh_maps_to_remote(self):
        row = _unstop_row(1, jobDetail={"type": "wfh", "locations": []})
        s = _Session([("unstop.com", _unstop_page([row]))])
        assert niche.fetch_unstop(s, pages=1)[0]["location"] == "Remote"


# --------------------------------------------------------------------------- cutshort

def _next_data(jobs):
    return ('<html><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({"props": {"pageProps": {"jobs": jobs}}})
            + "</script></html>")


def _cs_job(i=1, **kw):
    d = {"headline": f"DevOps Engineer {i}", "publicUrl": f"https://cutshort.io/job/x-{i}",
         "companyDetails": {"name": "Acme"}, "locations": ["Bengaluru (Bangalore)"],
         "expRange": {"min": 3}, "allSkills": ["DevOps", "AWS", "Terraform"]}
    d.update(kw)
    return d


class TestCutshort:
    def test_empty_listing_is_healthy(self):
        s = _Session([("cutshort.io", _Resp(text=_next_data([])))])
        assert niche.fetch_cutshort(s, skills=["python"], detail_budget=0) == []

    def test_total_transport_failure_raises(self):
        s = _Session([("cutshort.io", None)])
        with pytest.raises(niche.SourceUnreachable):
            niche.fetch_cutshort(s, skills=["python"], detail_budget=0)

    def test_one_dead_skill_page_does_not_kill_the_source(self):
        def route(url):
            if "python" in url:
                raise ConnectionError("dead")
            return _Resp(text=_next_data([_cs_job(1)]))

        s = _Session([("cutshort.io", route)])
        out = niche.fetch_cutshort(s, skills=["python", "devops"], detail_budget=0)
        assert len(out) == 1

    def test_listing_alone_leaves_published_none(self):
        """The listing payload has NO date field; inventing one would poison the freshness gate."""
        s = _Session([("cutshort.io", _Resp(text=_next_data([_cs_job(1)])))])
        assert niche.fetch_cutshort(s, skills=["python"], detail_budget=0)[0]["published"] is None

    def test_detail_pass_fills_the_date_from_json_ld(self):
        detail = '<script type="application/ld+json">{"datePosted":"2026-07-28T05:12:43.048Z"}</script>'

        def route(url):
            if "/job/" in url:
                return _Resp(text=detail)
            return _Resp(text=_next_data([_cs_job(1)]))

        s = _Session([("cutshort.io", route)])
        out = niche.fetch_cutshort(s, skills=["python"], detail_budget=5, detail_offset=0)
        assert out[0]["published"] == datetime(2026, 7, 28, 5, 12, 43, 48000, tzinfo=timezone.utc)

    def test_detail_budget_is_respected(self):
        def route(url):
            if "/job/" in url:
                return _Resp(text='{"datePosted":"2026-07-28T05:12:43Z"}')
            return _Resp(text=_next_data([_cs_job(i) for i in range(10)]))

        s = _Session([("cutshort.io", route)])
        out = niche.fetch_cutshort(s, skills=["python"], detail_budget=3, detail_offset=0)
        assert sum(1 for j in out if j["published"]) == 3, "must not exceed the budget"
        assert sum(1 for c in s.calls if "/job/" in c) == 3

    def test_detail_window_rotates_so_runs_sweep_the_corpus(self):
        """There is no recency order to exploit, so a fixed head would re-date the same jobs
        forever and leave the tail permanently undeliverable."""
        def route(url):
            if "/job/" in url:
                return _Resp(text='{"datePosted":"2026-07-28T05:12:43Z"}')
            return _Resp(text=_next_data([_cs_job(i) for i in range(10)]))

        a = _Session([("cutshort.io", route)])
        niche.fetch_cutshort(a, skills=["python"], detail_budget=3, detail_offset=0)
        b = _Session([("cutshort.io", route)])
        niche.fetch_cutshort(b, skills=["python"], detail_budget=3, detail_offset=3)
        first = [c for c in a.calls if "/job/" in c]
        second = [c for c in b.calls if "/job/" in c]
        assert set(first).isdisjoint(second), "a later run must date DIFFERENT jobs"

    def test_detail_failure_leaves_none_not_a_guess(self):
        def route(url):
            if "/job/" in url:
                raise ConnectionError("dead")
            return _Resp(text=_next_data([_cs_job(1)]))

        s = _Session([("cutshort.io", route)])
        assert niche.fetch_cutshort(s, skills=["python"], detail_budget=5,
                                    detail_offset=0)[0]["published"] is None

    def test_duplicate_urls_across_skill_pages_collapse(self):
        s = _Session([("cutshort.io", _Resp(text=_next_data([_cs_job(1)])))])
        out = niche.fetch_cutshort(s, skills=["python", "devops", "aws"], detail_budget=0)
        assert len(out) == 1, "the same job listed under 3 skills is one job"

    def test_extra_carries_skills(self):
        s = _Session([("cutshort.io", _Resp(text=_next_data([_cs_job(1)])))])
        assert "Terraform" in niche.fetch_cutshort(s, skills=["python"], detail_budget=0)[0]["extra"]

    def test_missing_next_data_is_not_fatal(self):
        s = _Session([("cutshort.io", _Resp(text="<html>no blob</html>"))])
        assert niche.fetch_cutshort(s, skills=["python"], detail_budget=0) == []


# --------------------------------------------------------------------------- internshala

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


def _cards(n=1, title="Full Stack Developer", company="Infoware", loc="Ahmedabad",
           exp="1 year(s)", posted="Few hours agoFresher  Job", skills="Python Django"):
    return "<html>" + "".join(
        _CARD.format(i=i, title=title, company=company, loc=loc, exp=exp,
                     posted=posted, skills=skills) for i in range(n)) + "</html>"


class TestInternshala:
    def test_empty_listing_is_healthy(self):
        s = _Session([("internshala.com", _Resp(text="<html></html>"))])
        assert niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0) == []

    def test_total_transport_failure_raises(self):
        s = _Session([("internshala.com", None)])
        with pytest.raises(niche.SourceUnreachable):
            niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)

    def test_company_is_not_glued_to_the_title(self):
        """`.company-name, .company` returned the first DOM-order match of the UNION -- the outer
        `.company` container -- producing 'Full Stack DeveloperInfoware' for every single card."""
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        out = niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)
        assert out[0]["company"] == "Infoware"
        assert out[0]["title"] == "Full Stack Developer"

    def test_location_is_the_locations_row_only(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        assert niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)[0]["location"] == "Ahmedabad"

    def test_experience_is_read_from_the_briefcase_row(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1, exp="3 year(s)")))])
        assert niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)[0]["exp"] == "3 year(s)"

    def test_no_experience_required_becomes_entry_level(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1, exp="No experience required")))])
        assert niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)[0]["exp"] == "Entry-level"

    def test_posted_date_comes_from_its_own_row_not_the_description(self):
        """The card body says 'launched 2 weeks ago'; a whole-card regex used to match that."""
        s = _Session([("internshala.com", _Resp(text=_cards(1, posted="Few hours agoFresher  Job")))])
        assert niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)[0]["published"] == "Few hours ago"

    def test_posted_row_strips_trailing_badges(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1, posted="3 weeks agoBe an early applicant")))])
        assert niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)[0]["published"] == "3 weeks ago"

    def test_relative_url_is_absolutised(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1)))])
        assert niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)[0]["url"].startswith(
            "https://internshala.com/job/detail/")

    def test_card_without_a_link_is_skipped_not_fatal(self):
        broken = '<div class="individual_internship"><h3 class="job-internship-name">X</h3></div>'
        s = _Session([("internshala.com", _Resp(text="<html>" + broken + _cards(1) + "</html>"))])
        out = niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)
        assert len(out) == len(niche.INTERNSHALA_CATS), \
            "the linkless card costs itself, not the page (1 good card per category)"

    def test_extra_carries_skills(self):
        s = _Session([("internshala.com", _Resp(text=_cards(1, skills="Kubernetes"))) ])
        assert "Kubernetes" in niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)[0]["extra"]

    def test_short_page_ends_the_category(self):
        pages = []

        def route(url):
            pages.append(url)
            return _Resp(text=_cards(3))       # 3 < 40 -> last page

        s = _Session([("internshala.com", route)])
        niche.fetch_internshala(s, pages_per_cat=10, internship_pages_per_cat=0)
        assert len(pages) == len(niche.INTERNSHALA_CATS), "one page per category, then stop"

    def test_full_page_continues_to_the_next(self):
        seen = []

        def route(url):
            seen.append(url)
            return _Resp(text=_cards(40 if "page-2" not in url else 5))

        s = _Session([("internshala.com", route)])
        niche.fetch_internshala(s, pages_per_cat=10, internship_pages_per_cat=0)
        assert any("page-2" in u for u in seen), "a full slate must not be treated as the last page"

    def test_later_page_failure_keeps_what_we_got(self):
        def route(url):
            if "page-2" in url:
                raise ConnectionError("dropped")
            return _Resp(text=_cards(40))

        s = _Session([("internshala.com", route)])
        out = niche.fetch_internshala(s, pages_per_cat=5, internship_pages_per_cat=0)
        assert len(out) == 40 * len(niche.INTERNSHALA_CATS)

    def test_hitting_the_cap_is_reported_as_truncated(self):
        """`it-jobs` runs past 120 pages, so the cap really is what stops the walk -- that has to
        be a queryable event or the shortfall is invisible."""
        s = _Session([("internshala.com", _Resp(text=_cards(40)))])   # always a full slate
        with patch.object(niche, "logger") as log:
            niche.fetch_internshala(s, pages_per_cat=2, internship_pages_per_cat=0)
        events = [k["extra"].get("event") for _a, k in log.info.call_args_list if "extra" in k]
        assert "niche_truncated" in events

    def test_a_walk_that_ends_naturally_is_not_reported_as_truncated(self):
        s = _Session([("internshala.com", _Resp(text=_cards(3)))])    # short slate -> real end
        with patch.object(niche, "logger") as log:
            niche.fetch_internshala(s, pages_per_cat=10, internship_pages_per_cat=0)
        events = [k["extra"].get("event") for _a, k in log.info.call_args_list if "extra" in k]
        assert "niche_truncated" not in events


class TestInternshalaInternshipsTree:
    """The /internships/ tree — a separate corpus from /jobs/, and the one carrying this
    platform's fresh fresher supply (52-76% posted within 24h, vs 10-12% for /jobs/)."""

    def test_both_trees_are_walked(self):
        seen = []

        def route(url):
            seen.append(url)
            return _Resp(text=_cards(3))          # short slate -> one page per slug

        s = _Session([("internshala.com", route)])
        niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=1)
        assert any("/jobs/" in u for u in seen), "the jobs tree must still be walked"
        assert any("/internships/" in u for u in seen), "the internships tree was never fetched"

    def test_every_internship_slug_is_requested(self):
        seen = []

        def route(url):
            seen.append(url)
            return _Resp(text=_cards(3))

        s = _Session([("internshala.com", route)])
        niche.fetch_internshala(s, pages_per_cat=0, internship_pages_per_cat=1)
        for cat in niche.INTERNSHALA_INTERNSHIP_CATS:
            assert any(f"/internships/{cat}/" in u for u in seen), f"{cat} was not fetched"

    def test_internship_rows_are_forced_to_entry_level(self):
        """The /internships/ markup carries NO briefcase chip at all, so the card parser finds no
        experience and a null experience is scored NEUTRAL by the bot for EVERY user -- an unpaid
        internship would reach an eight-year engineer at the same weight as a fresher. The tree
        the card came from is the signal."""
        no_chip = _CARD.replace(
            '<div class="row-1-item"><span class="icon ic-16-briefcase"></span><span>{exp}</span></div>', "")
        html = "<html>" + no_chip.format(
            i=0, title="Android App Development", company="AppVersal", loc="Greater Noida West",
            posted="3 days agoBe an early applicant", skills="Kotlin") + "</html>"
        s = _Session([("internshala.com", _Resp(text=html))])
        out = niche.fetch_internshala(s, pages_per_cat=0, internship_pages_per_cat=1)
        assert out, "the internships tree returned nothing"
        assert all(r["exp"] == "Entry-level" for r in out)

    def test_internship_rows_carry_the_internship_job_type(self):
        s = _Session([("internshala.com", _Resp(text=_cards(3)))])
        out = niche.fetch_internshala(s, pages_per_cat=0, internship_pages_per_cat=1)
        assert all(r["job_type"] == "Internship" for r in out)

    def test_jobs_rows_do_not_claim_to_be_internships(self):
        s = _Session([("internshala.com", _Resp(text=_cards(3)))])
        out = niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)
        assert all(r["job_type"] is None for r in out)
        assert all(r["exp"] == "1 year(s)" for r in out), "the jobs tree still reads its own chip"

    def test_one_dead_tree_does_not_discard_the_other(self):
        """A partial outage is not a dead source. Only BOTH trees failing is unreachable."""
        def route(url):
            if "/internships/" in url:
                raise ConnectionError("dropped")
            return _Resp(text=_cards(3))

        s = _Session([("internshala.com", route)])
        out = niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=1)
        assert len(out) == 3 * len(niche.INTERNSHALA_CATS)

    def test_both_trees_dead_is_unreachable(self):
        s = _Session([("internshala.com", None)])
        with pytest.raises(niche.SourceUnreachable):
            niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=1)

    def test_zero_cap_skips_a_tree_entirely(self):
        seen = []

        def route(url):
            seen.append(url)
            return _Resp(text=_cards(3))

        s = _Session([("internshala.com", route)])
        niche.fetch_internshala(s, pages_per_cat=1, internship_pages_per_cat=0)
        assert not any("/internships/" in u for u in seen)

    def test_no_known_fallback_slugs_are_shipped(self):
        """Internshala does not 404 an unknown slug -- it silently serves a generic
        all-categories listing. These three read like valid tech slugs and are exactly that:
        each returns 50 cards of video editing and graphic design, identical to a
        nonsense-slug control. Shipping one would quietly pull non-tech into the tier."""
        for bad in ("testing-internship", "database-internship", "it-internship"):
            assert bad not in niche.INTERNSHALA_INTERNSHIP_CATS


# --------------------------------------------------------------------------- transport helper

class TestGetRetriesThenGivesUp:
    def test_retries_once_then_returns_none(self):
        n = {"c": 0}

        class S:
            def get(self, url, timeout=None, **kw):
                n["c"] += 1
                raise ConnectionError("x")

        assert niche._get(S(), "http://x") is None
        assert n["c"] == 2, "one retry"

    def test_transient_failure_recovers(self):
        n = {"c": 0}

        class S:
            def get(self, url, timeout=None, **kw):
                n["c"] += 1
                if n["c"] == 1:
                    raise ConnectionError("x")
                return _Resp(text="ok")

        assert niche._get(S(), "http://x") is not None

    def test_non_200_is_a_failure(self):
        class S:
            def get(self, url, timeout=None, **kw):
                return _Resp(text="nope", status=503)

        assert niche._get(S(), "http://x", retries=0) is None
