import os
import tempfile

import pytest

from src.config import Config


NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def _temp_registry(monkeypatch):
    from src.registry import db as rdb
    path = os.path.join(tempfile.mkdtemp(), "scans.db")
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", path, raising=False)
    rdb.reset()
    yield
    rdb.reset()


def _seed(provider="internshala", pages=1):
    from src.registry import listings
    specs = [{"source": provider, "kind": "jobs", "slug": "engineering",
              "page": page, "poll_tier": "fast", "floor_tier": "fast"}
             for page in range(1, pages + 1)]
    listings.seed_targets(specs, now=NOW)


def test_legacy_pages_are_retired_and_one_root_starts_one_generation():
    from src.registry import db as rdb
    from src.registry import scans
    _seed(pages=3)
    assert scans.migrate_page_targets("internshala") == 2
    assert scans.start_due_generations("internshala", now=NOW + 10_000, limit=10) == 1
    claimed = scans.claim("internshala", 10, owner="worker", now=NOW + 10_000)
    assert len(claimed) == 1
    assert claimed[0]["continuation"]["page"] == 1
    active = rdb.connect().execute(
        "SELECT COUNT(*) FROM scan_generations WHERE state='active'").fetchone()[0]
    assert active == 1


def test_three_pages_are_one_generation_and_two_continuations():
    from src.registry import scans
    _seed()
    scans.start_due_generations("internshala", now=NOW + 10_000)
    one = scans.claim("internshala", 1, owner="w", now=NOW + 10_000)[0]
    scans.complete(one["work_id"], owner="w", rows_seen=100, new_rows=4,
                   next_continuation={"page": 2, "cursor": None, "offset": 100,
                                      "old_page_streak": 0}, now=NOW + 10_001)
    two = scans.claim("internshala", 1, owner="w", now=NOW + 10_002)[0]
    scans.complete(two["work_id"], owner="w", rows_seen=100, new_rows=1,
                   next_continuation={"page": 3, "cursor": None, "offset": 200,
                                      "old_page_streak": 0}, now=NOW + 10_003)
    three = scans.claim("internshala", 1, owner="w", now=NOW + 10_004)[0]
    scans.complete(three["work_id"], owner="w", rows_seen=20, new_rows=0,
                   terminal_reason="short_page", now=NOW + 10_005)
    counts = scans.counts("internshala")
    assert counts["generations"] == {"complete": 1}
    assert counts["work"] == {"complete": 3}


def test_expired_lease_resumes_exact_page_without_overlapping_root():
    from src.registry import scans
    _seed()
    scans.start_due_generations("internshala", now=NOW + 10_000)
    first = scans.claim("internshala", 1, owner="crashed", now=NOW + 10_000,
                        lease_seconds=10)[0]
    assert scans.start_due_generations("internshala", now=NOW + 100_000) == 0
    resumed = scans.claim("internshala", 1, owner="replacement", now=NOW + 10_011)[0]
    assert resumed["work_id"] == first["work_id"]
    assert resumed["continuation"] == first["continuation"]


def test_provider_error_retries_without_blocking_another_provider():
    from src.registry import scans
    _seed("internshala")
    _seed("unstop")
    scans.start_due_generations(["internshala", "unstop"], 10, now=NOW + 10_000)
    failed = scans.claim("internshala", 1, owner="w", now=NOW + 10_000)[0]
    scans.retry(failed["work_id"], owner="w", error="timeout", now=NOW + 10_001)
    healthy = scans.claim("unstop", 1, owner="w", now=NOW + 10_001)
    assert len(healthy) == 1


def test_scan_failures_feed_the_cross_target_provider_breaker():
    from src.registry import health, listings, scans
    listings.seed_targets([
        {"source": "internshala", "kind": "jobs", "slug": f"role-{i}", "page": 1,
         "poll_tier": "fast", "floor_tier": "fast"}
        for i in range(3)
    ], now=NOW)
    scans.start_due_generations("internshala", 3, now=NOW + 10_000)
    for offset in range(3):
        item = scans.claim("internshala", 1, owner="w", now=NOW + 10_000 + offset)[0]
        scans.retry(item["work_id"], owner="w", error="timeout",
                    failure_kind="transient", now=NOW + 10_000 + offset)
    state = health.get("provider", "internshala")
    assert state["state"] == "open" and state["reason_code"] == "transient"


def test_next_root_due_is_anchored_before_a_slow_scan_finishes():
    from src.registry import db as rdb
    from src.registry import scans
    _seed()
    scans.start_due_generations("internshala", now=NOW + 10_000)
    root_due = rdb.connect().execute(
        "SELECT next_poll_at FROM listing_targets WHERE page=1").fetchone()[0]
    item = scans.claim("internshala", 1, owner="w", now=NOW + 10_000)[0]
    scans.complete(item["work_id"], owner="w", terminal_reason="short_page",
                   now=NOW + 200_000)
    after = rdb.connect().execute(
        "SELECT next_poll_at FROM listing_targets WHERE page=1").fetchone()[0]
    assert after == root_due
    assert after < NOW + 200_000, "deadline miss must remain visible instead of drifting"


def test_expired_scan_is_terminal_and_not_reclaimed():
    from src.registry import db as rdb
    from src.registry import scans
    _seed()
    scans.start_due_generations("internshala", now=NOW + 10_000)
    deadline = rdb.connect().execute(
        "SELECT deadline_at FROM scan_generations").fetchone()[0]
    assert scans.claim("internshala", 1, owner="late", now=deadline) == []
    generation = rdb.connect().execute(
        "SELECT state,terminal_reason FROM scan_generations").fetchone()
    assert tuple(generation) == ("incomplete", "deadline_expired")


def test_fetch_exception_backoff_does_not_charge_the_provider_breaker():
    """A bug in our own fetch code backs off that page only; the provider stays usable."""
    from src.registry import health, listings, scans
    listings.seed_targets([
        {"source": "internshala", "kind": "jobs", "slug": f"role-{i}", "page": 1,
         "poll_tier": "fast", "floor_tier": "fast"}
        for i in range(3)
    ], now=NOW)
    scans.start_due_generations("internshala", 3, now=NOW + 10_000)
    for offset in range(3):
        item = scans.claim("internshala", 1, owner="w", now=NOW + 10_000 + offset)[0]
        state = scans.retry(item["work_id"], owner="w", error="ValueError: bad payload",
                            failure_kind="fetch_exception", classify_provider=False,
                            now=NOW + 10_000 + offset)
        assert state == "retry_wait"
    assert (health.get("provider", "internshala") or {}).get("state") in (None, "closed")
