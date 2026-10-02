"""Capacity watch: does the admin alert fire on the right signal, and stay silent otherwise?

The alert exists to warn BEFORE Atlas M0 fills. Jobs carry a TTL, so the collection reaches a
steady state of `retention_days x daily_ingest` -- meaning the ingest RATE is the real limit and
current disk usage is a lagging indicator. These tests pin that projection logic, because a
monitoring rule that never fires is worse than none (it reads as "all clear").
"""
from unittest.mock import MagicMock, patch

import pytest

import main as m
from src.config import Config


MB = 1024 * 1024


def _fake_db(*, ingest_24h, n_jobs, jobs_storage_mb, jobs_index_mb, total_mb,
             compressed_total_mb=None):
    """A Database() stand-in exposing only what run_capacity_check touches.

    Sizes are the UNCOMPRESSED numbers Atlas M0 bills (`dataSize`/`size`). `storageSize` is the
    compressed disk size, which the check must ignore; it defaults to a third of the data.
    """
    db = MagicMock()
    compressed = compressed_total_mb if compressed_total_mb is not None else total_mb / 3

    def command(name, *a, **k):
        if name == "dbstats":
            return {"dataSize": total_mb * MB, "indexSize": 0,
                    "storageSize": compressed * MB}
        if name == "collstats":
            return {"size": jobs_storage_mb * MB, "storageSize": jobs_storage_mb / 3 * MB,
                    "totalIndexSize": jobs_index_mb * MB}
        return {}

    db.db.command.side_effect = command
    db.jobs.count_documents.side_effect = lambda q=None, *a, **k: (
        ingest_24h if (q and "added_at" in q) else n_jobs)
    return db


@pytest.fixture
def capture(monkeypatch):
    """Intercept the admin alert instead of hitting the bot service."""
    seen = {}

    def fake_try(send):
        class C:
            def send_capacity_alert(self, reason, ingest, used, pct, proj, ret):
                seen.update(reason=reason, ingest=ingest, used=used,
                            pct=pct, proj=proj, ret=ret)
                return True
        return send(C())

    monkeypatch.setattr("src.notifier.admin_alerts.try_admin_alert", fake_try)
    return seen


def _run(db, capture, **cfg):
    for k, v in cfg.items():
        setattr(Config, k, v)
    with patch("src.database.db.Database", return_value=db):
        m.run_capacity_check()
    return capture


def test_quiet_when_well_under_budget(capture):
    """Today's real numbers: ~5k/day, ~45 MB. Must NOT alert."""
    db = _fake_db(ingest_24h=5_000, n_jobs=10_000, jobs_storage_mb=30,
                  jobs_index_mb=7, total_mb=45)
    out = _run(db, capture, CAPACITY_ALERT_ENABLED=True, CAPACITY_ALERT_JOBS_PER_DAY=15_000,
               CAPACITY_ALERT_PROJECTED_PCT=75, CAPACITY_LIMIT_MB=512)
    assert out == {}, f"alerted when it should not have: {out}"


def test_fires_on_ingest_rate(capture):
    """Rate over threshold alerts even when the projection is comfortably inside budget.

    Deliberately tiny documents (0.12 KB/job) so the projection branch canNOT trip -- otherwise
    this test would pass for the wrong reason, since projection is evaluated first.
    """
    db = _fake_db(ingest_24h=20_000, n_jobs=10_000, jobs_storage_mb=1,
                  jobs_index_mb=0.2, total_mb=45)
    out = _run(db, capture, CAPACITY_ALERT_ENABLED=True, CAPACITY_ALERT_JOBS_PER_DAY=15_000,
               CAPACITY_ALERT_PROJECTED_PCT=75, CAPACITY_LIMIT_MB=512)
    assert out, "rate breach did not alert"
    assert out["ingest"] == 20_000
    assert "ingest" in out["reason"], f"expected the RATE branch, got: {out['reason']}"
    assert out["proj"] < 0.75 * 512, "projection should be inside budget for this case"


def test_fires_on_projection_before_disk_is_full(capture):
    """The whole point: 45 MB used today, but the retention window at this rate blows the budget.

    60k/day x 2d retention x ~3.7 KB/job ~= 444 MB -> 88% of 512 MB, while the CURRENT number
    is a comfortable 8.8%. A usage-based rule would stay silent right up to failure.
    """
    db = _fake_db(ingest_24h=60_000, n_jobs=10_000, jobs_storage_mb=30,
                  jobs_index_mb=7, total_mb=45)
    out = _run(db, capture, CAPACITY_ALERT_ENABLED=True, CAPACITY_ALERT_JOBS_PER_DAY=999_999,
               CAPACITY_ALERT_PROJECTED_PCT=75, CAPACITY_LIMIT_MB=512)
    assert out, "projection breach did not alert"
    assert "projected" in out["reason"]
    assert out["pct"] < 20, "current usage was low -- proves this fired on projection, not usage"
    assert out["proj"] > 0.75 * 512


def test_disabled_flag_silences_everything(capture):
    db = _fake_db(ingest_24h=10_000_000, n_jobs=10_000, jobs_storage_mb=30,
                  jobs_index_mb=7, total_mb=45)
    out = _run(db, capture, CAPACITY_ALERT_ENABLED=False, CAPACITY_ALERT_JOBS_PER_DAY=1,
               CAPACITY_ALERT_PROJECTED_PCT=1, CAPACITY_LIMIT_MB=512)
    assert out == {}


def test_never_raises_when_mongo_is_down(capture):
    """Monitoring must not take down ingestion."""
    db = MagicMock()
    db.db.command.side_effect = RuntimeError("no primary")
    _run(db, capture, CAPACITY_ALERT_ENABLED=True, CAPACITY_ALERT_JOBS_PER_DAY=1,
         CAPACITY_ALERT_PROJECTED_PCT=1, CAPACITY_LIMIT_MB=512)
    assert capture == {}


def test_per_job_cost_is_measured_not_hardcoded(capture):
    """Cost/job must come from live collstats: embeddings pushed it from ~1.1 KB to ~2.6 KB, and
    a hardcoded constant would have silently under-projected."""
    heavy = _fake_db(ingest_24h=5_000, n_jobs=10_000, jobs_storage_mb=300,
                     jobs_index_mb=70, total_mb=400)
    out = _run(heavy, capture, CAPACITY_ALERT_ENABLED=True,
               CAPACITY_ALERT_JOBS_PER_DAY=999_999, CAPACITY_ALERT_PROJECTED_PCT=75,
               CAPACITY_LIMIT_MB=512)
    assert out, "fat documents should push the projection over budget"


def test_measures_the_uncompressed_size_atlas_bills(capture):
    """2026-09-29: Atlas blocked writes at dataSize 434 + index 90 = 524 MB while the compressed
    storageSize + index read 348 MB. The check read the compressed number and never warned."""
    db = _fake_db(ingest_24h=1_000, n_jobs=10_000, jobs_storage_mb=30,
                  jobs_index_mb=7, total_mb=524, compressed_total_mb=348)
    out = _run(db, capture, CAPACITY_ALERT_ENABLED=True, CAPACITY_ALERT_JOBS_PER_DAY=999_999,
               CAPACITY_ALERT_PROJECTED_PCT=75, CAPACITY_LIMIT_MB=512)
    assert out, "over-quota database did not alert"
    assert out["used"] == pytest.approx(524, abs=1)
