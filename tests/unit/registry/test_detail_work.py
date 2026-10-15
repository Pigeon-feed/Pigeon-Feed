from src.config import Config
from src.registry import db as rdb
from src.registry import detail_work
from datetime import datetime, timedelta, timezone

from src.pipeline.freshness import POLICY_VERSION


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


def test_deadline_projection_expires_known_work_but_preserves_unknown(
        tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    boundary = datetime.fromtimestamp(150, tz=timezone.utc).isoformat()
    known = detail_work.enqueue(
        "workday", "wd:known", "known", {"deliverable_until": boundary}, now=100)
    unknown = detail_work.enqueue(
        "workday", "wd:unknown", "unknown", {"deliverable_until": "not-a-date"}, now=100)
    expired = detail_work.expire_due("workday", now=151)
    assert [row["work_key"] for row in expired] == [known]
    assert detail_work.claim("workday", 5, now=151)[0]["work_key"] == unknown


def test_deadline_sweep_expires_an_abandoned_lease(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    boundary = datetime.fromtimestamp(110, tz=timezone.utc).isoformat()
    key = detail_work.enqueue(
        "workday", "wd:leased", "leased", {"deliverable_until": boundary}, now=100)
    assert detail_work.claim("workday", 1, now=101, lease_seconds=10)

    assert detail_work.expire_due("workday", now=105) == []
    assert detail_work.expire_due("workday", now=112)[0]["work_key"] == key
    assert detail_work.counts("workday") == {"freshness_expired": 1}


def test_pre_v3_linkedin_deadline_is_clamped_during_projection(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    old_boundary = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
    key = detail_work.enqueue("linkedin", "li:old", "fp", {
        "deliverable_until": old_boundary.isoformat(),
        "job": {"published": (old_boundary - timedelta(hours=24)).isoformat()},
    }, now=100)
    row = rdb.connect().execute(
        "SELECT deliverable_until_at FROM detail_work WHERE work_key=?", (key,)).fetchone()
    assert row[0] == int((old_boundary - timedelta(hours=12)).timestamp())


def test_current_linkedin_deadline_is_projected_without_recalculation(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    boundary = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
    key = detail_work.enqueue("linkedin", "li:new", "fp", {
        "deliverable_until": boundary.isoformat(),
        "freshness_policy_version": POLICY_VERSION,
        "publication_precision": "hour",
    }, now=100)
    row = rdb.connect().execute(
        "SELECT deliverable_until_at FROM detail_work WHERE work_key=?", (key,)).fetchone()
    assert row[0] == int(boundary.timestamp())


def test_route_failures_remain_recoverable_beyond_six_attempts(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    boundary = datetime.fromtimestamp(20_000, tz=timezone.utc).isoformat()
    key = detail_work.enqueue(
        "linkedin", "li:1", "fp", {
            "deliverable_until": boundary,
            "freshness_policy_version": POLICY_VERSION,
        }, now=100)
    due = 101
    for attempt in range(8):
        assert detail_work.claim("linkedin", 1, now=due)
        assert detail_work.retry(key, error="blocked_429", now=due,
                                 base_seconds=1) == "retry_wait"
        row = rdb.connect().execute(
            "SELECT attempts,next_attempt_at,state FROM detail_work WHERE work_key=?",
            (key,)).fetchone()
        assert row["attempts"] == attempt + 1
        assert row["state"] == "retry_wait"
        due = int(row["next_attempt_at"])
    assert detail_work.counts("linkedin") == {"retry_wait": 1}


def test_recovery_prefers_fresh_debt_but_does_not_starve_old_retry(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    old = detail_work.enqueue("linkedin", "li:old", "old", {}, now=100)
    assert detail_work.claim("linkedin", 1, now=101)
    detail_work.retry(old, now=102, base_seconds=1)
    fresh = [detail_work.enqueue("linkedin", f"li:{i}", f"fp{i}", {}, now=2_000 + i)
             for i in range(8)]

    claimed = []
    for offset in range(8):
        row = detail_work.claim("linkedin", 1, now=2_100 + offset)[0]
        claimed.append(row["work_key"])
        detail_work.settle(row["work_key"], "complete_checked_unstated",
                           now=2_100 + offset)

    assert claimed[0] in fresh
    assert old in claimed, "the durable 7:1 recovery turn must still drain old retry debt"


def test_enqueue_can_report_whether_it_created_new_debt(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    first, created = detail_work.enqueue(
        "linkedin", "li:1", "fp", {}, now=100, return_created=True)
    second, recreated = detail_work.enqueue(
        "linkedin", "li:1", "fp", {}, now=101, return_created=True)
    assert first == second
    assert created is True and recreated is False


def test_twenty_minute_late_alert_is_durable_and_one_shot(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    key = detail_work.enqueue("linkedin", "li:late", "fp", {}, now=100)
    first = detail_work.claim("linkedin", 1, now=1_301)[0]
    assert first["work_key"] == key and first["late_alert_due"] is True
    detail_work.release(key, now=1_302)
    second = detail_work.claim("linkedin", 1, now=1_303)[0]
    assert second["late_alert_due"] is False


def test_success_keeps_the_last_retry_cause(tmp_path, monkeypatch):
    """Release soak: settle() wrote last_error=None on completion, wiping why it retried."""
    _db(tmp_path, monkeypatch)
    key = detail_work.enqueue("linkedin", "li:1", "fp", {"n": 1}, now=100)
    detail_work.claim("linkedin", 1, now=101)
    detail_work.retry(key, error="blocked_429", now=102)
    detail_work.claim("linkedin", 1, now=10_000)
    detail_work.settle(key, "complete_with_experience", now=10_001)
    row = rdb.connect().execute(
        "SELECT state,last_error,last_retry_error FROM detail_work WHERE work_key=?",
        (key,)).fetchone()
    assert tuple(row) == ("complete_with_experience", None, "blocked_429")


def test_legacy_ledger_gains_the_retry_cause_column(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    conn = rdb.connect()
    conn.execute("DROP TABLE detail_work")
    conn.execute(
        "CREATE TABLE detail_work (work_key TEXT PRIMARY KEY, provider TEXT NOT NULL, "
        "source_listing_key TEXT NOT NULL, content_fingerprint TEXT NOT NULL, "
        "payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', "
        "attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at INTEGER NOT NULL DEFAULT 0, "
        "lease_until INTEGER, last_error TEXT, created_at INTEGER NOT NULL, "
        "updated_at INTEGER NOT NULL)")
    conn.commit()
    monkeypatch.setattr(detail_work, "_schema_connection", None)
    key = detail_work.enqueue("ats", "gh:1", "fp", {"n": 1}, now=100)
    detail_work.retry(key, error="timeout", now=101)
    columns = {row[1] for row in rdb.connect().execute("PRAGMA table_info(detail_work)")}
    assert {"last_retry_error", "deliverable_until_at"} <= columns
