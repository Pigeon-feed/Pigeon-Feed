"""Taleo (`tl`) through the ATS adapter, the board-scan queue and the detail adapter.

Taleo has both kinds of zone in one platform: one whose list states the date (the usual rule:
only a fresh row buys a detail request) and one whose list has no date (the `date_from_detail`
rule: an India row buys one request to learn it).
"""
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from src.adapters.ats import AtsAdapter
from src.adapters.detail import DetailAdapter
from src.sources import ats

SECTION_PAGE = "<html><title>Job Search</title>" + "x" * 6000 + "portal=460210089</html>"
FACET = {"id": "LOCATION", "facetValueResults": [
    {"id": "200001233", "text": "India", "quantity": "409", "level": 1}]}


def _day(days_ago):
    value = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return value.strftime("%b %d, %Y").replace(" 0", " ")


def _dated_row(n, days_ago=0, location="IN-MH-Pune"):
    return {"jobId": 3000 + n, "contestNo": f"PUN{n:04d}", "linkedColumn": 0,
            "locationsColumns": [1], "column": [f"Assistant Manager {n}", f'["{location}"]',
                                                _day(days_ago)]}


def _undated_row(n, location="IND-MM-Mumbai"):
    return {"jobId": 5000 + n, "contestNo": f"MUM{n:04d}", "linkedColumn": 1,
            "locationsColumns": [2], "column": [f"MUM{n:04d}", "Field Engineer",
                                                f'["{location}"]']}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    from src.config import Config
    from src.registry import db as rdb

    ats._taleo_sites.clear()
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "taleo.db"))
    rdb.reset()
    conn = rdb.connect()
    conn.execute(
        "INSERT INTO ats_boards(id,ats,slug,company_name,next_poll_at,source) "
        "VALUES('tl:hyatt/1','tl','hyatt/1','Hyatt',0,'test')")
    conn.commit()
    monkeypatch.setattr(
        "src.database.db.Database.filter_detail_candidates",
        lambda self, rows: {row["source_listing_key"] for row in rows})
    yield conn
    ats._taleo_sites.clear()
    rdb.reset()


def _serve(monkeypatch, rows, job_pages=None):
    """Serve the section page, the India-scoped listing and job pages by requisition number."""
    posts = []

    def _get_text(url, timeout=20):
        if "jobsearch.ftl" in url:
            return SECTION_PAGE
        number = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["job"][0]
        return (job_pages or {}).get(number)

    def _post_json_typed(url, payload, *, headers=None, timeout=20):
        selected = payload["filterSelectionParam"]["searchFilterSelections"][1]["selectedValues"]
        page = payload["pageNo"]
        posts.append((page, selected[0] if selected else None))
        chunk = rows[(page - 1) * 25: page * 25] if selected else []
        return ({"requisitionList": chunk, "facetResults": [FACET],
                 "pagingData": {"pageSize": 25, "totalCount": len(rows)}},
                "changed", None, None)

    monkeypatch.setattr(ats, "_get_text", _get_text)
    monkeypatch.setattr(ats, "_post_json_typed", _post_json_typed)
    return posts


def _job_page(*fields):
    encoded = ",".join("'" + urllib.parse.quote(str(v), safe="!*") + "'" for v in fields)
    return ("<script>api.fillList('requisitionDescriptionInterface', 'descRequisition', "
            f"[{encoded}]);</script>")


def _run_scan(conn):
    import time
    from src.registry import board_scans

    now = int(time.time())
    board = dict(conn.execute("SELECT * FROM ats_boards").fetchone())
    board_scans.start("ats", board, provider="taleo", now=now)
    units = 0
    while units < 30:
        claimed = board_scans.claim("ats", 1, owner="worker", now=now + units)
        if not claimed:
            break
        adapter = AtsAdapter(claimed_scan_work=claimed[0], claim_owner="worker",
                             drain_details=False)
        assert adapter.fetch() == []
        adapter.commit({})
        units += 1
    return units


def test_60_rows_become_three_restart_safe_pages_of_one_scope(registry, monkeypatch):
    posts = _serve(monkeypatch, [_dated_row(i) for i in range(60)])
    assert _run_scan(registry) == 3
    # One unscoped lookup for the facet id, then every page under the same scope.
    assert posts == [(1, None), (1, "200001233"), (2, "200001233"), (3, "200001233")]
    generation = registry.execute(
        "SELECT state,pages_completed,rows_seen FROM board_scan_generations").fetchone()
    assert tuple(generation) == ("complete", 3, 60)
    assert tuple(registry.execute(
        "SELECT total_count,india_count,fetch_outcome FROM ats_boards").fetchone()) == (
        60, 60, "changed")


def test_a_page_with_more_rows_than_its_stated_size_is_retried_not_counted(registry, monkeypatch):
    """Measured on Worley: a plain request of page two can be answered with the 100-row list
    another client's `pageSize` left on the zone. Those are not rows 26-50, so the page must
    wait. The generation keeps its place and the board gets no result yet."""
    rows = [_dated_row(i) for i in range(60)]
    _serve(monkeypatch, rows)
    plain = ats._post_json_typed

    def kept_list(url, payload, *, headers=None, timeout=20):
        data, outcome, kind, retry_at = plain(url, payload, headers=headers, timeout=timeout)
        if payload["pageNo"] == 2:
            data = dict(data, requisitionList=rows[:40])        # 40 rows, states 25
        return data, outcome, kind, retry_at

    monkeypatch.setattr(ats, "_post_json_typed", kept_list)
    assert _run_scan(registry) == 2                     # page one, then page two once
    generation = registry.execute(
        "SELECT state,pages_completed,rows_seen FROM board_scan_generations").fetchone()
    assert tuple(generation) == ("active", 1, 25)
    page = registry.execute(
        "SELECT state,attempts,last_error FROM board_page_work "
        "ORDER BY page_index DESC LIMIT 1").fetchone()
    assert (page["state"], page["attempts"]) == ("retry_wait", 1)
    assert "transient" in page["last_error"]
    assert registry.execute("SELECT fetch_outcome FROM ats_boards").fetchone()[0] is None


def test_with_a_list_date_only_a_fresh_row_buys_a_detail(registry, monkeypatch):
    from src.registry import detail_work

    _serve(monkeypatch, [_dated_row(1, days_ago=0), _dated_row(2, days_ago=1),
                         _dated_row(3, days_ago=9), _dated_row(4, days_ago=200)])
    _run_scan(registry)
    queued = {work["payload"]["job"]["id"] for work in detail_work.claim("ats", 10)}
    assert queued == {3001, 3002}


def test_without_a_list_date_every_india_row_buys_one_detail(registry, monkeypatch):
    from src.registry import detail_work

    _serve(monkeypatch, [_undated_row(1), _undated_row(2)])
    _run_scan(registry)
    assert detail_work.counts("ats") == {"pending": 2}
    _run_scan(registry)                                  # the next visit buys nothing new
    assert detail_work.counts("ats") == {"pending": 2}


def test_the_detail_unit_builds_a_complete_raw_job(registry, monkeypatch):
    from src.pipeline.freshness import evaluate
    from src.pipeline.location_contract import parse_location
    from src.registry import detail_work

    _serve(monkeypatch, [_undated_row(7)], {"MUM0007": _job_page(
        "5007", "Field Engineer", "MUM0007", "Worley", "IND-MM-Mumbai", _day(1), _day(-29),
        "!*!<p>You will supervise site construction. 7+ years of experience.</p>")})
    _run_scan(registry)
    work = detail_work.claim("ats", 1)[0]
    adapter = DetailAdapter("ats", claimed_work=work)
    raw = adapter.fetch()[0]

    assert raw.company == "Hyatt"                   # the catalog name; the page says "Job Search"
    assert raw.source == "taleo.net"
    assert raw.url == ("https://hyatt.taleo.net/careersection/1/jobdetail.ftl"
                       "?job=MUM0007&lang=en")
    assert (raw.source_account_id, raw.source_listing_id) == ("tl:hyatt/1", "5007")
    assert "supervise site construction" in raw.role_evidence_raw
    assert raw.experience and raw.experience_source == "jd_numeric"
    assert raw.publication_provenance == "taleo.job_page_posting_date"
    verdict = evaluate(raw)
    assert verdict.decision == "fresh" and verdict.freshness_policy == "ats-calendar-day-48h"
    assert parse_location(raw.location, structured_places=raw.structured_places,
                          india_context=raw.india_context).india_eligibility == "eligible"
