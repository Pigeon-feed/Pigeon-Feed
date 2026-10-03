"""Trakstar Hire (`tk`) through the ATS adapter: the real `fetch_trakstar` with only the HTTP
call replaced.

Trakstar's feed carries the date, the place and the description, so a row needs no detail
request: every row that is not foreign becomes a RawJob, and the pipeline's clock decides.
"""
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import pytest

from src.adapters.ats import AtsAdapter
from src.sources import ats


def _pub(days_ago):
    day = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return day.strftime("%a, %d %b %Y 00:00:00 +0530")


def _item(code, title, city="Bengaluru", state="Karnataka", country="India", days_ago=0):
    return (f"<item><title>{escape(title)}</title>"
            f"<link>http://whatfix101.hire.trakstar.com/jobs/{code}</link>"
            f"<description>{escape('<p>Lead the integration team. 6+ years of experience.</p>')}"
            f"</description><pubDate>{_pub(days_ago)}</pubDate>"
            f"<job:locationCity>{city}</job:locationCity><job:locationState>{state}"
            f"</job:locationState><job:locationCountry>{country}</job:locationCountry>"
            f"<job:positionType>full_time</job:positionType></item>")


def _feed(*items):
    return ('<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel '
            'xmlns:job="https://recruiterbox.com/rss/job/"><title>Jobs at Whatfix</title>'
            + "".join(items) + "</channel></rss>")


@pytest.fixture
def board(tmp_path, monkeypatch):
    from src.config import Config
    from src.registry import db as rdb

    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "trakstar.db"))
    rdb.reset()
    conn = rdb.connect()
    conn.execute(
        "INSERT INTO ats_boards(id,ats,slug,company_name,next_poll_at,source) "
        "VALUES('tk:whatfix101','tk','whatfix101','Whatfix Catalog Name',0,'test')")
    conn.commit()
    yield conn, dict(conn.execute("SELECT * FROM ats_boards").fetchone())
    rdb.reset()


def _serve(monkeypatch, text):
    calls = []

    def _get_text_typed(url, *, headers=None, timeout=20):
        calls.append(url)
        return (text, "changed", None, None) if isinstance(text, str) else text
    monkeypatch.setattr(ats, "_get_text_typed", _get_text_typed)
    return calls


def test_every_row_that_is_not_foreign_becomes_a_raw_job_without_a_detail(board, monkeypatch):
    from src.registry import detail_work

    conn, row = board
    calls = _serve(monkeypatch, _feed(
        _item("fk1", "Integration Lead"),
        _item("fk2", "Account Manager", days_ago=9),
        _item("fk3", "Sales Lead", city="Chicago", state="IL", country="United States"),
        _item("fk4", "Customer Success Head", city="Bengaluru/Gurugram", state="", country="")))
    adapter = AtsAdapter(claimed_boards=[row], claim_owner="w", drain_details=False)
    raws = adapter.fetch()
    adapter.commit({})

    assert calls == ["https://whatfix101.hire.trakstar.com/jobfeeds/whatfix101"]
    assert sorted(raw.source_listing_id for raw in raws) == ["fk1", "fk2", "fk4"]
    assert detail_work.counts("ats") == {}                # nothing waits for a job page
    total, india, outcome = conn.execute(
        "SELECT total_count,india_count,fetch_outcome FROM ats_boards").fetchone()
    assert (total, india, outcome) == (4, 3, "changed")


def test_the_raw_job_is_complete_and_the_contracts_read_it(board, monkeypatch):
    from src.pipeline.freshness import evaluate
    from src.pipeline.location_contract import parse_location

    _conn, row = board
    _serve(monkeypatch, _feed(_item("fk1", "Integration Lead"),
                              _item("fk2", "Account Manager", days_ago=9)))
    raws = {raw.source_listing_id: raw
            for raw in AtsAdapter(claimed_boards=[row], claim_owner="w",
                                  drain_details=False).fetch()}
    raw = raws["fk1"]
    assert raw.company == "Whatfix"                   # the feed names the company
    assert raw.source == "trakstar.com"
    assert raw.url == "https://whatfix101.hire.trakstar.com/jobs/fk1/"
    assert raw.source_account_id == "tk:whatfix101"
    assert "Lead the integration team" in raw.role_evidence_raw
    assert parse_location(raw.location, structured_places=raw.structured_places,
                          work_mode=raw.work_mode).india_eligibility == "eligible"
    fresh, old = evaluate(raw), evaluate(raws["fk2"])
    assert fresh.decision == "fresh" and fresh.publication_provenance == "trakstar.rss_pubDate"
    assert old.decision == "stale"


def test_a_tenant_that_is_gone_is_absent_and_never_empty(board, monkeypatch):
    conn, row = board
    _serve(monkeypatch, (None, "failed", "absent", None))
    adapter = AtsAdapter(claimed_boards=[row], claim_owner="w", drain_details=False)
    assert adapter.fetch() == []
    adapter.commit({})
    outcome, status = conn.execute(
        "SELECT fetch_outcome,last_status FROM ats_boards").fetchone()
    assert outcome == "failed" and status != "empty"
