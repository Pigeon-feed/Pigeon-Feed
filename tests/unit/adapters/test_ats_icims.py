"""iCIMS (`ic`) through the ATS adapter, the board-scan queue and the detail adapter.

iCIMS is the first ATS platform whose LIST has no date: the date is on the job page. That needs
one rule in the shared adapter, and this file pins it:

  * an India row with no list date buys ONE detail request;
  * a foreign row, or a row the list marks as clearly old, buys none;
  * the request is not bought again on the next visit;
  * the job is stored only if the job page's date is inside the delivery window.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.adapters.ats import AtsAdapter
from src.adapters.detail import DetailAdapter
from src.sources import ats

SLUG = "careers-quest"


def _card(job_id, location, label=None):
    date = ('<div class="col-xs-6 header right"><span class="sr-only field-label">Posted Date'
            f'</span>\n<span title="10/2/2026 11:58 AM">\n{label}</span></div>' if label else "")
    return (f'<li class="iCIMS_JobCardItem"><div class="row">{date}<div class="col-xs-12 title">'
            f'<a href="https://{SLUG}.icims.com/jobs/{job_id}/role/job?in_iframe=1" '
            f'class="iCIMS_Anchor" title="{job_id} - Engineer">'
            '<span class="sr-only field-label">Title</span><h3>Engineer</h3></a></div>'
            '<dl class="iCIMS_JobHeaderGroup"><div class="iCIMS_JobHeaderTag">'
            '<dt class="iCIMS_JobHeaderField"><span class="sr-only field-label">Location</span>'
            f'</dt><dd class="iCIMS_JobHeaderData"><span>{location}</span></dd></div></dl>'
            '</div></li>')


def _listing(cards, page=1, pages=1):
    return ('<html><head><title>Job Listings at Quest</title></head><body>'
            f'<ul class="iCIMS_JobsTable">{"".join(cards)}</ul>'
            f'<div class="iCIMS_Paging">Page {page} of {pages}</div></body></html>')


def _job_page(date_posted):
    posting = {"@type": "JobPosting", "title": "Engineer", "datePosted": date_posted,
               "description": "<p>You will build billing systems. 3+ years of experience.</p>",
               "jobLocation": [{"address": {"addressCountry": "IN",
                                            "addressLocality": "Hyderabad",
                                            "addressRegion": "TG"}}]}
    return f'<script type="application/ld+json">{json.dumps(posting)}</script>'


@pytest.fixture
def registry(tmp_path, monkeypatch):
    from src.config import Config
    from src.registry import db as rdb

    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "icims.db"))
    rdb.reset()
    conn = rdb.connect()
    conn.execute("INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
                 "VALUES(?,?,?,0,'test')", (f"ic:{SLUG}", "ic", SLUG))
    conn.commit()
    monkeypatch.setattr(
        "src.database.db.Database.filter_detail_candidates",
        lambda self, rows: {row["source_listing_key"] for row in rows})
    yield conn
    rdb.reset()


def _serve(monkeypatch, pages, job_pages=None):
    """Serve listing pages by page number and job pages by job id. Records every URL."""
    calls = []

    def _get_text_as_browser(url, *, profile, timeout=25):
        calls.append(url)
        if "/jobs/search" in url:
            page = int(url.rsplit("&pr=", 1)[1])
            return pages[page], "changed", None, None
        job_id = url.split("/jobs/")[1].split("/")[0]
        answer = (job_pages or {}).get(job_id)
        if answer is None:
            return None, "failed", "transient", None
        return answer, "changed", None, None

    monkeypatch.setattr(ats, "_get_text_as_browser", _get_text_as_browser)
    return calls


def _run_scan(conn):
    import time
    from src.registry import board_scans

    now = int(time.time())
    board = dict(conn.execute("SELECT * FROM ats_boards").fetchone())
    board_scans.start("ats", board, provider="icims", now=now)
    units = 0
    while units < 20:
        claimed = board_scans.claim("ats", 1, owner="worker", now=now + units)
        if not claimed:
            break
        adapter = AtsAdapter(claimed_scan_work=claimed[0], claim_owner="worker",
                             drain_details=False)
        assert adapter.fetch() == []
        adapter.commit({})
        units += 1
    return units


def test_an_india_row_with_no_list_date_buys_one_detail_request(registry, monkeypatch):
    from src.registry import detail_work

    _serve(monkeypatch, [_listing([
        _card("1", "APJ-IN-TG-Hyderabad"),                      # India, no date: buys a detail
        _card("2", "US-IN-Indianapolis"),                       # Indiana: foreign
        _card("3", "IN-Remote", label="3 weeks ago"),           # India, but clearly old
        _card("4", "IN-KA-Bengaluru", label="4 hours ago"),     # India, recent label
        _card("5", "US-NY-New York | IN-MH-Pune"),              # India is the second location
    ])])
    assert _run_scan(registry) == 1
    queued = {work["payload"]["job"]["id"]: work for work in detail_work.claim("ats", 10)}
    assert set(queued) == {"1", "4", "5"}
    # With no date there is no real boundary, so the debt gets the widest window a fresh row
    # could still have. Without one, a failing request would be retried for ever.
    deadline = datetime.fromisoformat(queued["1"]["payload"]["deliverable_until"])
    assert timedelta(hours=47) < deadline - datetime.now(timezone.utc) <= timedelta(hours=48)
    # All five rows were read; four are India-eligible (the old one too).
    assert tuple(registry.execute(
        "SELECT india_count, fetch_outcome FROM ats_boards").fetchone()) == (4, "changed")


def _posted_today():
    """iCIMS writes a US date as 04:00 UTC. Before 04:00 UTC "today at 04:00" is still in
    the future and is rightly refused, so the most recent date that has already begun is
    used: today after 04:00 UTC, yesterday before it."""
    return (datetime.now(timezone.utc) - timedelta(hours=4)).strftime("%Y-%m-%dT04:00:00.000Z")


def test_the_request_is_not_bought_again_on_the_next_visit(registry, monkeypatch):
    from src.registry import detail_work

    today = _posted_today()
    calls = _serve(monkeypatch, [_listing([_card("1", "APJ-IN-TG-Hyderabad")])],
                   {"1": _job_page(today)})
    _run_scan(registry)
    work = detail_work.claim("ats", 1)[0]
    adapter = DetailAdapter("ats", claimed_work=work)
    assert len(adapter.fetch()) == 1
    adapter.commit({})
    assert detail_work.counts("ats") == {"complete_with_experience": 1}

    _run_scan(registry)                                         # the same card, three hours on
    assert detail_work.counts("ats") == {"complete_with_experience": 1}
    assert sum("/jobs/1/" in url for url in calls) == 1


def test_the_job_page_date_decides_freshness(registry, monkeypatch):
    from src.pipeline.freshness import evaluate
    from src.pipeline.location_contract import parse_location
    from src.registry import detail_work

    today = _posted_today()
    old = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%dT04:00:00.000Z")
    _serve(monkeypatch, [_listing([_card("1", "APJ-IN-TG-Hyderabad"),
                                   _card("2", "APJ-IN-TG-Hyderabad")])],
           {"1": _job_page(today), "2": _job_page(old)})
    _run_scan(registry)
    raws = {}
    for work in detail_work.claim("ats", 5):
        adapter = DetailAdapter("ats", claimed_work=work)
        raws[work["payload"]["job"]["id"]] = adapter.fetch()[0]
        adapter.commit({})

    fresh, stale = raws["1"], raws["2"]
    assert fresh.company == "Quest" and fresh.source == "icims.com"
    assert fresh.url == f"https://{SLUG}.icims.com/jobs/1/role/job"
    assert (fresh.source_account_id, fresh.source_listing_id) == (f"ic:{SLUG}", "1")
    assert "build billing systems" in fresh.role_evidence_raw
    assert fresh.publication_provenance == "icims.jsonld.datePosted"
    verdict = evaluate(fresh)
    assert verdict.decision == "fresh" and verdict.freshness_policy == "ats-calendar-day-48h"
    assert evaluate(stale).decision == "stale"       # stored nowhere; the pipeline drops it
    location = parse_location(fresh.location, structured_places=fresh.structured_places)
    assert location.india_eligibility == "eligible"


def test_a_two_page_board_is_two_restart_safe_units(registry, monkeypatch):
    from src.registry import detail_work

    calls = _serve(monkeypatch, [
        _listing([_card(str(i), "IN-KA-Bengaluru") for i in range(20)], page=1, pages=2),
        _listing([_card(str(100 + i), "IN-KA-Bengaluru") for i in range(7)], page=2, pages=2)])
    assert _run_scan(registry) == 2
    assert [url.rsplit("&pr=", 1)[1] for url in calls] == ["0", "1"]
    assert detail_work.counts("ats") == {"pending": 27}
    generation = registry.execute(
        "SELECT state,pages_completed,rows_seen FROM board_scan_generations").fetchone()
    assert tuple(generation) == ("complete", 2, 27)
    assert registry.execute("SELECT total_count FROM ats_boards").fetchone()[0] == 27


def test_a_platform_with_a_list_date_is_not_affected_by_the_new_rule(registry, monkeypatch):
    """Greenhouse rows carry their date. A stale one must still buy no detail request."""
    from src.registry import detail_work

    registry.execute("DELETE FROM ats_boards")
    registry.execute("INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
                     "VALUES('gh:acme','gh','acme',0,'test')")
    registry.commit()
    old = datetime.now(timezone.utc) - timedelta(days=30)
    rows = [{"id": 1, "title": "Engineer", "location": "Bengaluru, India",
             "url": "https://boards.greenhouse.io/acme/jobs/1", "published": old,
             "source_posted_value": old.isoformat(), "publication_precision": "exact",
             "publication_provenance": "greenhouse.first_published",
             "_detail_spec": {"provider": "greenhouse", "slug": "acme", "id": 1}},
            {"id": 2, "title": "Engineer", "location": "Bengaluru, India",
             "url": "https://boards.greenhouse.io/acme/jobs/2", "published": None,
             "source_posted_value": None, "publication_precision": "exact",
             "publication_provenance": "greenhouse.first_published",
             "_detail_spec": {"provider": "greenhouse", "slug": "acme", "id": 2}}]
    monkeypatch.setitem(ats.FETCHERS, "gh", lambda slug, etag=None: ats.AtsFetchResult(
        "Acme", rows, None))
    board = dict(registry.execute("SELECT * FROM ats_boards").fetchone())
    adapter = AtsAdapter(claimed_boards=[board], claim_owner="worker", drain_details=False)
    assert adapter.fetch() == []
    assert detail_work.counts("ats") == {}
