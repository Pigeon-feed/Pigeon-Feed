from src.config import Config
from src.registry import db as rdb
from src.registry import detail_work
from datetime import datetime, timezone


def _db(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "detail.db"), raising=False)
    rdb.reset()


def test_detail_unit_is_idempotent_and_restart_durable(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    first = detail_work.enqueue("ats", "gh:acme:1", "fp1", {"detail_spec": {"id": 1}},
                                now=100)
    second = detail_work.enqueue("ats", "gh:acme:1", "fp1", {"detail_spec": {"id": 1}},
                                 now=101)
    assert first == second
    rdb.reset()
    claimed = detail_work.claim("ats", 10, now=102)
    assert len(claimed) == 1 and claimed[0]["payload"]["detail_spec"]["id"] == 1


def test_one_retry_does_not_block_the_next_item(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    a = detail_work.enqueue("ats", "gh:a:1", "f1", {"n": 1}, now=100)
    b = detail_work.enqueue("ats", "gh:a:2", "f2", {"n": 2}, now=100)
    claimed = detail_work.claim("ats", 2, now=101)
    assert {row["work_key"] for row in claimed} == {a, b}
    detail_work.retry(a, error="timeout", now=102)
    detail_work.settle(b, "complete", now=102)
    assert detail_work.counts("ats") == {"complete": 1, "retry_wait": 1}


def test_abandoned_lease_is_reclaimed(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    key = detail_work.enqueue("workday", "wd:1", "fp", {"n": 1}, now=100)
    assert detail_work.claim("workday", 1, now=101, lease_seconds=10)
    assert detail_work.claim("workday", 1, now=105) == []
    assert detail_work.claim("workday", 1, now=112)[0]["work_key"] == key


def test_content_revision_gets_a_new_work_unit(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    a = detail_work.enqueue("ats", "gh:a:1", "old", {"v": 1}, now=100)
    detail_work.settle(a, "complete", now=101)
    b = detail_work.enqueue("ats", "gh:a:1", "new", {"v": 2}, now=102)
    assert a != b
    assert detail_work.counts("ats") == {"complete": 1, "pending": 1}


def test_retry_does_not_schedule_past_delivery_boundary(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    boundary = datetime.fromtimestamp(150, tz=timezone.utc).isoformat()
    key = detail_work.enqueue(
        "workday", "wd:1", "fp", {"deliverable_until": boundary}, now=100)
    assert detail_work.claim("workday", 1, now=101)
    state = detail_work.retry(key, error="timeout", now=120, base_seconds=60)
    assert state == "freshness_expired"
    assert detail_work.counts("workday") == {"freshness_expired": 1}
