"""HireBridge (`hb`) through the ATS adapter: the real `fetch_hirebridge` with only the HTTP call
replaced. The listing API carries the date, the place and the description, so no row waits for
a detail request: every row that is not foreign becomes a RawJob, and the pipeline's clock
decides."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.adapters.ats import AtsAdapter
from src.sources import ats


def _date(days_ago):
    day = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return f"{day.month}/{day.day}/{day.year}"


def _row(jid, title, country="IN", name="IND- MH- Pune", days_ago=0):
    return {"companyid": "7648", "companyname": "Kibo Commerce", "joblistid": jid,
            "jobtitle": title, "joblocname": name, "jobloccountry": country,
            "jobtypename": "Full Time", "publicdate": _date(days_ago),
            "description": "<p>Own the release pipeline. 4+ years of experience.</p>",
            "url": f"https://recruit.hirebridge.com/v3/careercenter/v2/details.aspx?jid={jid}"
                   "&cid=7648&bid=1",
            "location": {"name": name, "country": country, "isremote": False}}


@pytest.fixture
def board(tmp_path, monkeypatch):
    from src.config import Config
    from src.registry import db as rdb

    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "hirebridge.db"))
    rdb.reset()
    conn = rdb.connect()
    conn.execute("INSERT INTO ats_boards(id,ats,slug,company_name,next_poll_at,source) "
                 "VALUES('hb:7648','hb','7648','Kibo',0,'test')")
    conn.commit()
    yield conn, dict(conn.execute("SELECT * FROM ats_boards").fetchone())
    rdb.reset()


def _serve(monkeypatch, answer):
    monkeypatch.setattr(ats, "_get_text_typed", lambda url, *, headers=None, timeout=20: (
        answer if isinstance(answer, tuple) else (answer, "changed", None, None)))


def test_every_row_that_is_not_foreign_becomes_a_raw_job_without_a_detail(board, monkeypatch):
    from src.pipeline.freshness import evaluate
    from src.pipeline.location_contract import parse_location
    from src.registry import detail_work

    conn, row = board
    _serve(monkeypatch, json.dumps(json.dumps([
        _row("1", "DevOps Engineer"), _row("2", "Incident Manager", days_ago=9),
        _row("3", "Account Executive", country="us", name="US-TX-Austin")])))
    adapter = AtsAdapter(claimed_boards=[row], claim_owner="w", drain_details=False)
    raws = {raw.source_listing_id: raw for raw in adapter.fetch()}
    adapter.commit({})

    assert sorted(raws) == ["1", "2"]
    assert detail_work.counts("ats") == {}
    raw = raws["1"]
    assert raw.company == "Kibo Commerce" and raw.source == "hirebridge.com"
    assert raw.source_account_id == "hb:7648"
    assert "Own the release pipeline" in raw.role_evidence_raw
    assert parse_location(raw.location, structured_places=raw.structured_places,
                          work_mode=raw.work_mode).india_eligibility == "eligible"
    assert evaluate(raw).decision == "fresh" and evaluate(raws["2"]).decision == "stale"
    assert tuple(conn.execute(
        "SELECT total_count,india_count,fetch_outcome FROM ats_boards").fetchone()) == (
        3, 2, "changed")


def test_a_rate_limited_board_is_a_failure_never_an_empty_board(board, monkeypatch):
    conn, row = board
    _serve(monkeypatch, (None, "failed", "rate_limited", None))
    adapter = AtsAdapter(claimed_boards=[row], claim_owner="w", drain_details=False)
    assert adapter.fetch() == []
    adapter.commit({})
    assert conn.execute("SELECT fetch_outcome FROM ats_boards").fetchone()[0] == "failed"
