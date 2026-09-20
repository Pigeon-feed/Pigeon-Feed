"""Every scheduled job must survive a busy worker pool.

APScheduler's default `misfire_grace_time` is ONE SECOND. A job that cannot be dispatched
within a second of its slot is DISCARDED, not deferred. The blocking pool has 5 workers shared
by 12 jobs, and a source tick really does hold one for 9-56 seconds (p50-p99, measured on the
server), so any job left on the default was being dropped whenever a tick was in flight.

The one that mattered most was `detail_enrich_job`: the second-chance experience sweep, on a
4-minute interval, whose whole value is running often enough to beat the delivery grace window.
"""
import inspect
import re
from datetime import datetime, timedelta, timezone

import pytest
from apscheduler.triggers.interval import IntervalTrigger

import main


SOURCE = inspect.getsource(main.main)
# every add_job(...) call in main(), as one text block each
CALLS = re.findall(r"scheduler\.add_job\((.*?)\n\n", SOURCE + "\n\n", re.S)


def _job_ids():
    return re.findall(r'id="([a-z_]+)"', SOURCE)


def test_every_scheduled_job_sets_a_grace():
    """A property over the file, so a NEW add_job cannot quietly land on the 1-second default."""
    missing = []
    for call in re.finditer(r"scheduler\.add_job\(((?:[^()]|\([^()]*\))*)\)", SOURCE, re.S):
        body = call.group(1)
        jid = re.search(r'id="([a-z_]+)"', body)
        if jid and "misfire_grace_time" not in body:
            missing.append(jid.group(1))
    assert not missing, f"these jobs would be DISCARDED rather than run late: {missing}"


def test_every_scheduled_job_is_singleton_and_coalesces():
    """`max_instances=1` stops a slow job stacking copies on a 5-worker pool; `coalesce`
    collapses a backlog into one run instead of replaying every missed slot at once."""
    bad = []
    for call in re.finditer(r"scheduler\.add_job\(((?:[^()]|\([^()]*\))*)\)", SOURCE, re.S):
        body = call.group(1)
        jid = re.search(r'id="([a-z_]+)"', body)
        if jid and ("max_instances=1" not in body or "coalesce=True" not in body):
            bad.append(jid.group(1))
    assert not bad, f"these jobs can stack or replay: {bad}"


def test_the_jobs_we_expect_are_all_there():
    """Guards the two properties above against silently passing on an empty match."""
    ids = set(_job_ids())
    assert {"maintenance_lane", "detail_enrich_job", "delivery_job"} <= ids
    assert {"janitor_job", "capacity_check", "registry_reconcile", "registry_gauges",
            "listing_seen_prune"}.isdisjoint(ids), "durable tasks must have one owner"


# ------------------------------------------------------------------ the helper itself
@pytest.mark.parametrize("kwargs,expected", [
    ({"minutes": 4}, 240),          # detail enrich: one full cadence
    ({"minutes": 5}, 300),          # registry gauges
    ({"minutes": 20}, 1200),        # rss discovery
    ({"hours": 6}, 3600),           # reconcile: capped at an hour
    ({"hours": 24}, 3600),          # janitor: capped
    ({"minutes": 0.5}, 60),         # floored, never below a minute
])
def test_grace_is_one_cadence_clamped(kwargs, expected):
    assert main._grace(**kwargs) == expected


def test_grace_is_never_the_apscheduler_default():
    """1 second is the value that caused the bug; the helper must never produce it."""
    for m in (0.001, 0.5, 1, 4, 20, 60, 10_000):
        assert main._grace(minutes=m) >= 60


def test_recurring_jobs_do_not_use_positive_jitter():
    assert "jitter=" not in SOURCE


def test_detail_and_delivery_phases_never_collide_over_a_day():
    start = datetime(2026, 9, 20, tzinfo=timezone.utc)
    detail = IntervalTrigger(minutes=4, start_date=start + timedelta(seconds=75))
    delivery = IntervalTrigger(minutes=15, start_date=start + timedelta(seconds=105))

    def fires(trigger):
        points, previous, now = [], None, start
        while True:
            nxt = trigger.get_next_fire_time(previous, now)
            if nxt is None or nxt >= start + timedelta(days=1):
                return points
            points.append(nxt)
            previous, now = nxt, nxt

    assert set(fires(detail)).isdisjoint(fires(delivery))
