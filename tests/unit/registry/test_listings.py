"""The listing queue + seen-URL cache: pacing, discovery, and the cache contract.

These two tables are what turn an aggregator sweep from a ~400-request burst every two hours
into a flat trickle, and what stops the same 35k listings being re-parsed and re-upserted on
every pass. The rules that matter:

  * a tick is BOUNDED and takes the soonest-due work first;
  * a productive page speeds up, a quiet one slows down, but NEVER past its own floor;
  * every page is re-read at least daily, whatever its history (the 24h floor);
  * nothing is marked seen until the caller says it was actually ingested.
"""
import os
import tempfile
import time

import pytest

from src.config import Config


@pytest.fixture(autouse=True)
def _temp_registry(monkeypatch):
    from src.registry import db as rdb
    path = os.path.join(tempfile.mkdtemp(), "listings.db")
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", path, raising=False)
    rdb.reset()
    yield
    rdb.reset()


@pytest.fixture
def L():
    from src.registry import listings
    return listings


def _spec(source="internshala", kind="jobs", slug="it-jobs", page=1, floor="fast", tier="fast"):
    return {"source": source, "kind": kind, "slug": slug, "page": page,
            "floor_tier": floor, "poll_tier": tier}


NOW = 1_800_000_000


class TestSeeding:
    def test_seeding_is_idempotent(self, L):
        assert L.seed_targets([_spec()], now=NOW) == 1
        assert L.seed_targets([_spec()], now=NOW) == 0, "a re-seed must not duplicate"
        assert L.count_targets() == 1

    def test_reseeding_never_resets_live_polling_state(self, L):
        L.seed_targets([_spec()], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10_000)[0]
        L.record_target_results([{"target": t, "ok": True, "rows_seen": 40, "new_rows": 5}],
                                now=NOW + 10_000)
        L.seed_targets([_spec()], now=NOW)          # e.g. a redeploy
        again = L.get_due_targets(5, now=NOW + 10 ** 6)[0]
        assert again["visits"] == 1 and again["poll_tier"] == "hot"

    def test_first_polls_are_spread_not_simultaneous(self, L):
        """A cold start would otherwise fire every target in the same second — exactly the
        burst this design exists to remove."""
        L.seed_targets([_spec(slug=f"s{i}") for i in range(40)], now=NOW)
        due_at = {t["next_poll_at"] for t in L.get_due_targets(100, now=NOW + 10 ** 6)}
        assert len(due_at) > 20, "seed times are spread across the window"
        assert L.get_due_targets(100, now=NOW) == [], "and none of them is due instantly"


class TestDueSelection:
    def test_only_due_targets_come_back(self, L):
        L.seed_targets([_spec(slug="a"), _spec(slug="b")], now=NOW)
        assert L.get_due_targets(10, now=NOW) == []
        assert len(L.get_due_targets(10, now=NOW + 10 ** 6)) == 2

    def test_limit_bounds_the_tick(self, L):
        L.seed_targets([_spec(slug=f"s{i}") for i in range(20)], now=NOW)
        assert len(L.get_due_targets(3, now=NOW + 10 ** 6)) == 3

    def test_soonest_due_first(self, L):
        L.seed_targets([_spec(slug=f"s{i}") for i in range(10)], now=NOW)
        due = L.get_due_targets(10, now=NOW + 10 ** 6)
        assert [t["next_poll_at"] for t in due] == sorted(t["next_poll_at"] for t in due)

    def test_inactive_targets_are_skipped(self, L):
        L.seed_targets([_spec()], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        L.record_target_results([{"target": t, "ok": True, "rows_seen": 0, "new_rows": 0,
                                  "exhausted": True}], now=NOW)
        assert L.get_due_targets(10, now=NOW + 10 ** 7) == []


class TestPacing:
    def _cycle(self, L, target, new_rows, now):
        L.record_target_results([{"target": target, "ok": True, "rows_seen": 40,
                                  "new_rows": new_rows}], now=now)
        return L.get_due_targets(5, now=now + 10 ** 6)[0]

    def test_a_productive_page_speeds_up(self, L):
        L.seed_targets([_spec(tier="medium")], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        t = self._cycle(L, t, new_rows=3, now=NOW)
        assert t["poll_tier"] == "fast"
        t = self._cycle(L, t, new_rows=3, now=NOW)
        assert t["poll_tier"] == "hot"

    def test_a_quiet_page_slows_down_but_stops_at_its_floor(self, L):
        """An UNORDERED listing puts new jobs on any page, so every page of it must keep
        sweeping at the freshness target however quiet it happens to be."""
        L.seed_targets([_spec(floor="fast", tier="fast")], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        for _ in range(8):
            t = self._cycle(L, t, new_rows=0, now=NOW)
        assert t["poll_tier"] == "fast"

    def test_a_recency_ordered_deep_page_may_reach_the_floor(self, L):
        L.seed_targets([_spec(source="internshala", kind="internships", slug="java-internship",
                              page=9, floor="floor", tier="fast")], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        for _ in range(8):
            t = self._cycle(L, t, new_rows=0, now=NOW)
        assert t["poll_tier"] == "floor"

    def test_one_quiet_visit_does_not_crash_a_good_page(self, L):
        """Hysteresis: a single quiet tick costs one step, not everything."""
        L.seed_targets([_spec(tier="hot")], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        t = self._cycle(L, t, new_rows=0, now=NOW)
        assert t["poll_tier"] == "fast"

    def test_nothing_is_ever_scheduled_beyond_the_daily_floor(self, L):
        """A hard product requirement: every page is fetched at least once a day whatever its
        history. It is also the backstop under the seen-cache."""
        from src.registry.listing_tiers import tier_interval_seconds, TIERS
        for tier in TIERS:
            assert tier_interval_seconds(tier) <= 24 * 3600 * 1.1

    def test_a_failed_fetch_backs_off_but_keeps_the_target_active(self, L):
        """A listing page that times out is far more likely to be a transient block than a
        permanent removal — only a clean empty answer retires a target."""
        L.seed_targets([_spec()], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        L.record_target_results([{"target": t, "ok": False}], now=NOW)
        after = L.get_due_targets(5, now=NOW + 10 ** 7)[0]
        assert after["is_active"] == 1 and after["last_status"] == "error"
        assert after["consecutive_failures"] == 1


class TestPageDiscovery:
    def test_a_full_slate_creates_the_next_page(self, L):
        L.seed_targets([_spec()], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        assert L.ensure_next_page(t, max_pages=10, now=NOW) is True
        assert L.count_targets() == 2

    def test_discovery_stops_at_the_rail(self, L):
        L.seed_targets([_spec(page=10)], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        assert L.ensure_next_page(t, max_pages=10, now=NOW) is False
        assert L.count_targets() == 1

    def test_discovery_is_idempotent(self, L):
        L.seed_targets([_spec()], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        L.ensure_next_page(t, max_pages=10, now=NOW)
        assert L.ensure_next_page(t, max_pages=10, now=NOW) is False
        assert L.count_targets() == 2

    def test_an_exhausted_page_is_revived_when_the_listing_grows_again(self, L):
        """Deactivating rather than deleting is what lets the queue track real depth in BOTH
        directions without anyone maintaining a page count."""
        L.seed_targets([_spec(page=1), _spec(page=2)], now=NOW)
        p2 = [t for t in L.get_due_targets(9, now=NOW + 10 ** 6) if t["page"] == 2][0]
        L.record_target_results([{"target": p2, "ok": True, "rows_seen": 0, "new_rows": 0,
                                  "exhausted": True}], now=NOW)
        assert L.count_targets(active_only=True) == 1
        p1 = [t for t in L.get_due_targets(9, now=NOW + 10 ** 7) if t["page"] == 1][0]
        L.ensure_next_page(p1, max_pages=10, now=NOW)
        assert L.count_targets(active_only=True) == 2


class TestSeenCache:
    def test_unknown_hashes_come_back_as_new(self, L):
        assert L.filter_new("unstop", ["a", "b"], now=NOW) == {"a", "b"}

    def test_marked_hashes_are_filtered_out(self, L):
        L.mark_seen("unstop", [("a", "https://x/a")], now=NOW)
        assert L.filter_new("unstop", ["a", "b"], now=NOW) == {"b"}

    def test_duplicates_within_one_call_are_handled(self, L):
        assert L.filter_new("unstop", ["a", "a", "b"], now=NOW) == {"a", "b"}

    def test_empty_input_is_cheap_and_safe(self, L):
        assert L.filter_new("unstop", [], now=NOW) == set()

    def test_a_hit_refreshes_last_seen_so_a_live_listing_stays_cached(self, L):
        L.mark_seen("unstop", [("a", "https://x/a")], now=NOW)
        L.filter_new("unstop", ["a"], now=NOW + 6 * 86400)
        assert L.prune_seen(ttl_days=7, now=NOW + 8 * 86400) == 0, "still listed -> still cached"

    def test_a_stale_entry_is_pruned_so_the_job_is_reparsed(self, L):
        L.mark_seen("unstop", [("a", "https://x/a")], now=NOW)
        assert L.prune_seen(ttl_days=7, now=NOW + 8 * 86400) == 1
        assert L.filter_new("unstop", ["a"], now=NOW + 8 * 86400) == {"a"}

    def test_large_batches_survive_the_sqlite_variable_limit(self, L):
        hashes = [f"h{i}" for i in range(1500)]
        L.mark_seen("unstop", [(h, f"https://x/{h}") for h in hashes], now=NOW)
        assert L.filter_new("unstop", hashes + ["brand-new"], now=NOW) == {"brand-new"}


class TestTwoStepRows:
    def test_unresolved_rows_are_queued_oldest_first_with_their_payload(self, L):
        L.mark_seen("cutshort", [("h2", "https://c/2", '{"title":"B"}')], resolved=False,
                    now=NOW + 100)
        L.mark_seen("cutshort", [("h1", "https://c/1", '{"title":"A"}')], resolved=False, now=NOW)
        pending = L.get_unresolved("cutshort", 10)
        assert [p["url_hash"] for p in pending] == ["h1", "h2"]
        assert pending[0]["payload"] == '{"title":"A"}'

    def test_resolving_takes_them_out_of_the_queue(self, L):
        L.mark_seen("cutshort", [("h1", "https://c/1", "{}")], resolved=False, now=NOW)
        L.mark_resolved(["h1"])
        assert L.get_unresolved("cutshort", 10) == []

    def test_an_unresolved_row_still_counts_as_seen(self, L):
        """Otherwise the same listing is re-queued for resolution on every single tick."""
        L.mark_seen("cutshort", [("h1", "https://c/1", "{}")], resolved=False, now=NOW)
        assert L.filter_new("cutshort", ["h1"], now=NOW) == set()

    def test_stats_separate_resolved_from_pending(self, L):
        L.mark_seen("cutshort", [("h1", "u1", "{}")], resolved=False, now=NOW)
        L.mark_seen("cutshort", [("h2", "u2")], resolved=True, now=NOW)
        assert L.seen_stats("cutshort") == {"total": 2, "unresolved": 1}


class TestStarvationSignal:
    """The seen-cache's one invisible failure: fetches succeed, nothing errors, and the feed
    silently stops producing. `source_zero_fetch` cannot see it because rows ARE fetched."""

    def test_a_tick_that_finds_something_resets_the_streak(self, L):
        L.note_tick_yield(rows_seen=50, new_rows=0)
        L.note_tick_yield(rows_seen=50, new_rows=0)
        assert L.note_tick_yield(rows_seen=50, new_rows=2) == 0

    def test_consecutive_barren_ticks_accumulate(self, L):
        for i in range(1, 4):
            assert L.note_tick_yield(rows_seen=50, new_rows=0) == i

    def test_a_tick_that_read_nothing_is_not_evidence(self, L):
        """An empty queue or a dead network is a different failure with its own alarms."""
        L.note_tick_yield(rows_seen=50, new_rows=0)
        assert L.note_tick_yield(rows_seen=0, new_rows=0) == 1, "streak held, not advanced"
