import pytest

from src.config import Config
from src.registry import db as rdb
from src.registry import maintenance


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "registry.db"))
    rdb.reset()
    yield
    rdb.reset()


def _defs(interval=100):
    return [{"task_name": "daily", "schedule_version": "v1",
             "interval_seconds": interval, "priority": 10}]


def test_restart_does_not_repeat_recent_success(reg):
    maintenance.reconcile(_defs(), now=1000)
    row = maintenance.claim("one", now=1000, lease_seconds=30)
    assert maintenance.finish("daily", row["lease_token"], outcome="success", now=1005)
    maintenance.reconcile(_defs(), now=1010)
    assert maintenance.claim("two", now=1010) is None
    assert maintenance.snapshot()[0]["next_due_at"] == 1100


def test_missed_periods_coalesce_and_stay_anchored(reg):
    maintenance.reconcile(_defs(), now=1000)
    row = maintenance.claim("one", now=1350)
    maintenance.finish("daily", row["lease_token"], outcome="success", now=1350)
    state = maintenance.snapshot()[0]
    assert state["last_scheduled_due_at"] == 1000
    assert state["next_due_at"] == 1400


def test_failure_stays_due_and_respects_retry(reg):
    maintenance.reconcile(_defs(), now=1000)
    row = maintenance.claim("one", now=1000)
    maintenance.finish("daily", row["lease_token"], outcome="transient_failure",
                       error_code="network", now=1002)
    state = maintenance.snapshot()[0]
    assert state["last_success_at"] is None and state["next_due_at"] == 1000
    assert state["retry_not_before"] > 1002 and state["failure_count"] == 1
    assert maintenance.claim("two", now=state["retry_not_before"] - 1) is None
    assert maintenance.claim("two", now=state["retry_not_before"])["task_name"] == "daily"


def test_expired_lease_recovers_and_old_owner_is_fenced(reg):
    maintenance.reconcile(_defs(), now=1000)
    old = maintenance.claim("old", now=1000, lease_seconds=30)
    assert maintenance.claim("new", now=1029) is None
    new = maintenance.claim("new", now=1030, lease_seconds=30)
    assert new and new["lease_token"] != old["lease_token"]
    assert not maintenance.finish("daily", old["lease_token"], outcome="success", now=1031)
    assert maintenance.finish("daily", new["lease_token"], outcome="success", now=1032)


def test_only_one_due_task_is_claimed_and_removed_tasks_are_disabled(reg):
    defs = _defs() + [{"task_name": "other", "schedule_version": "v1",
                       "interval_seconds": 100, "priority": 20}]
    maintenance.reconcile(defs, now=1000)
    first = maintenance.claim("one", now=1000)
    assert first["task_name"] == "daily"
    assert maintenance.claim("two", now=1000) is None
    maintenance.finish("daily", first["lease_token"], outcome="success", now=1000)
    second = maintenance.claim("two", now=1000)
    assert second["task_name"] == "other"
    maintenance.reconcile(_defs(), now=1001)
    states = {row["task_name"]: row for row in maintenance.snapshot()}
    assert states["other"]["enabled"] == 0


def test_schedule_version_change_is_deliberate(reg):
    maintenance.reconcile(_defs(), now=1000)
    row = maintenance.claim("one", now=1000)
    maintenance.finish("daily", row["lease_token"], outcome="success", now=1005)
    changed = [{"task_name": "daily", "schedule_version": "v2",
                "interval_seconds": 50, "priority": 10}]
    maintenance.reconcile(changed, now=1010)
    state = maintenance.snapshot()[0]
    assert state["schedule_version"] == "v2"
    assert state["last_success_at"] == 1005
    assert state["next_due_at"] == 1050


def test_claim_uses_the_selected_tasks_lease_duration(reg):
    maintenance.reconcile(_defs(), now=1000)
    row = maintenance.claim("one", now=1000, lease_seconds={"daily": 45})
    assert row["lease_until"] == 1045


def test_four_hour_restarts_cannot_starve_six_hour_or_daily_tasks(reg):
    definitions = [
        {"task_name": "six_hour", "schedule_version": "v1",
         "interval_seconds": 6 * 3600, "priority": 10},
        {"task_name": "daily", "schedule_version": "v1",
         "interval_seconds": 24 * 3600, "priority": 20},
    ]
    start = 1_000_000
    maintenance.reconcile(definitions, now=start)
    completed = {"six_hour": [], "daily": []}
    # Recreate the process manifest every four hours. Each boot services all currently due work;
    # the persisted boundary, not process age, decides whether it runs.
    for boot in range(start, start + 3 * 86400 + 1, 4 * 3600):
        maintenance.reconcile(definitions, now=boot)
        while True:
            row = maintenance.claim(f"boot-{boot}", now=boot)
            if row is None:
                break
            completed[row["task_name"]].append(row["next_due_at"])
            maintenance.finish(row["task_name"], row["lease_token"],
                               outcome="success", now=boot)
    assert completed["six_hour"] == [start + offset for offset in range(0, 3 * 86400 + 1,
                                                                        6 * 3600)]
    assert completed["daily"] == [start, start + 86400, start + 2 * 86400,
                                  start + 3 * 86400]
