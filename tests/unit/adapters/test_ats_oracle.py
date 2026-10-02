"""Oracle Recruiting Cloud (`oc`) through the ATS adapter, the board-scan queue and the detail
adapter: the real `fetch_oracle` with only the HTTP call replaced.

What must hold between the fetcher and the pipeline:
  * a large board is read one durable page per unit, to the end;
  * the India gate reads Oracle's country codes, so a foreign primary location with an India
    secondary location is kept and a foreign-only row is dropped;
  * only an India-eligible, fresh row buys a detail request;
  * the finished RawJob has the catalog's company name, a native identity and a day clock.
"""
from datetime import datetime, timedelta, timezone

import pytest

from src.adapters.ats import AtsAdapter
from src.adapters.detail import DetailAdapter
from src.sources import ats

HOST = "exl.fa.ocs.oraclecloud.com"
TODAY = datetime.now(timezone.utc).date().isoformat()
OLD = (datetime.now(timezone.utc) - timedelta(days=10)).date().isoformat()


def _row(rid, location="Noida, Uttar Pradesh, India", country="IN", posted=TODAY,
         secondary=()):
    return {"Id": str(rid), "Title": "Assistant Manager", "PrimaryLocation": location,
            "PrimaryLocationCountry": country, "PostedDate": posted,
            "ShortDescriptionStr": "Run the claims back office.", "WorkplaceTypeCode": None,
            "secondaryLocations": [{"Name": name, "CountryCode": code}
                                   for name, code in secondary]}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    from src.config import Config
    from src.registry import db as rdb

    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "oracle.db"))
    rdb.reset()
    conn = rdb.connect()
    conn.execute(
        "INSERT INTO ats_boards(id,ats,slug,company_name,board_url,next_poll_at,source) "
        "VALUES(?,?,?,?,?,0,'test')",
        (f"oc:{HOST}", "oc", HOST, "EXL",
         f"https://{HOST}/hcmUI/CandidateExperience/en/sites/CX_2"))
    conn.commit()
    monkeypatch.setattr(
        "src.database.db.Database.filter_detail_candidates",
        lambda self, rows: {row["source_listing_key"] for row in rows})
    yield conn
    rdb.reset()


def _serve(monkeypatch, rows):
    """Serve `rows` 200 at a time, like the real API, and record the offsets requested."""
    offsets = []

    def _get_text_with_etag(url, timeout=20, etag=None):
        offset = int(url.rsplit(",offset=", 1)[1])
        offsets.append(offset)
        page = rows[offset:offset + 200]
        return ({"items": [{"TotalJobsCount": len(rows) if page else 0,
                            "requisitionList": page}]}, None, "changed", None, None)

    monkeypatch.setattr(ats, "_get_text_with_etag", _get_text_with_etag)
    return offsets


def _run_scan(conn, now=None):
    """Claim and commit board pages until the generation has none left."""
    import time
    from src.registry import board_scans

    now = now or int(time.time())
    board = dict(conn.execute("SELECT * FROM ats_boards").fetchone())
    board_scans.start("ats", board, provider="oracle", now=now)
    units = 0
    while units < 50:
        claimed = board_scans.claim("ats", 1, owner="worker", now=now + units)
        if not claimed:
            break
        adapter = AtsAdapter(claimed_scan_work=claimed[0], claim_owner="worker",
                             drain_details=False)
        assert adapter.fetch() == []        # every Oracle row waits for its detail
        adapter.commit({})
        units += 1
    return units


def test_534_rows_become_three_restart_safe_pages_and_534_detail_units(registry, monkeypatch):
    from src.registry import detail_work

    offsets = _serve(monkeypatch, [_row(i) for i in range(534)])
    assert _run_scan(registry) == 3
    assert offsets == [0, 200, 400]
    assert detail_work.counts("ats") == {"pending": 534}
    generation = registry.execute(
        "SELECT state,pages_completed,rows_seen FROM board_scan_generations").fetchone()
    assert tuple(generation) == ("complete", 3, 534)
    board = registry.execute(
        "SELECT total_count,india_count,fetch_outcome,lease_owner FROM ats_boards").fetchone()
    assert tuple(board) == (534, 534, "changed", None)


def test_only_an_india_eligible_fresh_row_buys_a_detail_request(registry, monkeypatch):
    from src.registry import detail_work

    monkeypatch.setattr("src.config.Config.ATS_OC_LOCATION", "", raising=False)
    _serve(monkeypatch, [
        _row("india-fresh"),
        _row("india-old", posted=OLD),
        _row("foreign", location="Indianapolis, IN, United States", country="US"),
        _row("india-secondary", location="Seattle, WA, United States", country="US",
             secondary=[("Bengaluru, Karnataka, India", "IN")]),
    ])
    assert _run_scan(registry) == 1
    assert detail_work.counts("ats") == {"pending": 2}
    queued = {work["payload"]["job"]["id"] for work in detail_work.claim("ats", 10)}
    assert queued == {"india-fresh", "india-secondary"}
    # 3 of the 4 rows are India-eligible; the board total is what Oracle reported.
    assert tuple(registry.execute(
        "SELECT total_count,india_count FROM ats_boards").fetchone()) == (4, 3)


def test_an_empty_board_finishes_as_empty_not_failed(registry, monkeypatch):
    _serve(monkeypatch, [])
    assert _run_scan(registry) == 1
    assert registry.execute(
        "SELECT fetch_outcome FROM ats_boards").fetchone()[0] == "empty"


def test_a_broken_first_page_is_retried_and_never_recorded_as_empty(registry, monkeypatch):
    monkeypatch.setattr(ats, "_get_text_with_etag",
                        lambda url, timeout=20, etag=None: (None, None, "failed",
                                                             "rate_limited", None))
    assert _run_scan(registry) == 1
    page = registry.execute("SELECT state,last_error FROM board_page_work").fetchone()
    assert page["state"] == "retry_wait" and "rate_limited" in page["last_error"]
    assert registry.execute(
        "SELECT state FROM board_scan_generations").fetchone()[0] == "active"


def test_the_detail_unit_builds_a_complete_raw_job(registry, monkeypatch):
    from src.pipeline.freshness import evaluate
    from src.pipeline.location_contract import parse_location
    from src.registry import detail_work

    _serve(monkeypatch, [_row("7542")])
    _run_scan(registry)
    monkeypatch.setattr(ats, "_get_json", lambda url, timeout=20, retries=0, etag=None: {
        "items": [{"Id": "7542", "Title": "Assistant Manager",
                   "PrimaryLocation": "Noida, Uttar Pradesh, India",
                   "PrimaryLocationCountry": "IN",
                   "ExternalDescriptionStr": "<p>Minimum 6 years of experience in claims.</p>",
                   "ExternalResponsibilitiesStr": "<p>Lead a team of 12 processors.</p>",
                   "JobSchedule": "Full time", "WorkplaceTypeCode": "ORA_ON_SITE"}]})

    work = detail_work.claim("ats", 1)[0]
    adapter = DetailAdapter("ats", claimed_work=work)
    raws = adapter.fetch()

    assert len(raws) == 1
    raw = raws[0]
    assert raw.company == "EXL"                      # from the catalog, not from the host
    assert raw.source == "oraclecloud.com"
    assert raw.url == f"https://{HOST}/hcmUI/CandidateExperience/en/job/7542"
    assert (raw.source_account_id, raw.source_listing_id) == (f"oc:{HOST}", "7542")
    assert raw.identity_required is True
    assert "Lead a team of 12 processors" in raw.role_evidence_raw
    assert raw.role_evidence_source == "oracle_description"
    assert raw.experience and raw.experience_source == "jd_numeric"
    assert raw.job_type == "Full time" and raw.work_mode == "onsite"

    freshness = evaluate(raw)
    assert freshness.decision == "fresh"
    assert freshness.freshness_policy == "ats-calendar-day-48h"
    assert freshness.publication_provenance == "oracle.PostedDate"
    location = parse_location(raw.location, structured_places=raw.structured_places,
                              work_mode=raw.work_mode)
    assert location.india_eligibility == "eligible" and location.work_mode == "onsite"
