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


class TestVocabularyReconciliation:
    def test_warm_registry_adds_new_and_retires_removed_targets(self, L):
        old = [_spec(slug="keep"), _spec(slug="remove")]
        assert L.reconcile_targets("niche-test", old, "v1", now=NOW)["added"] == 2
        new = [_spec(slug="keep"), _spec(slug="add")]
        stats = L.reconcile_targets("niche-test", new, "v2", now=NOW + 1)
        assert stats == {"added": 1, "retired": 1, "unchanged": 1, "total": 2}
        due = L.get_due_targets(10, now=NOW + 10 ** 6)
        assert {t["slug"] for t in due} == {"keep", "add"}

    def test_same_version_cannot_silently_change_its_fingerprint(self, L):
        L.reconcile_targets("jobspy-test", [_spec(slug="a")], "v1", now=NOW)
        with pytest.raises(ValueError, match="version bump"):
            L.reconcile_targets("jobspy-test", [_spec(slug="b")], "v1", now=NOW + 1)

    def test_reconcile_persists_query_metadata(self, L):
        spec = {**_spec(slug="sales|India"), "state": "probe",
                "query_kind": "keyword", "canonical_role_id": "query.sales"}
        L.reconcile_targets("meta-test", [spec], "queries/v3", now=NOW)
        row = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        assert row["target_state"] == "probe"
        assert row["query_kind"] == "keyword"
        assert row["canonical_role_id"] == "query.sales"
        assert row["vocabulary_version"] == "queries/v3"

    def test_truncated_snapshot_is_rejected_before_any_retirement(self, L):
        with pytest.raises(ValueError, match="truncated"):
            L.reconcile_targets("guard-test", [_spec()], "v1", min_expected=2)

    def test_reintroduced_target_is_reactivated_by_new_generation(self, L):
        L.reconcile_provider_manifest("internshala", [_spec(slug="returning")], "v1", now=NOW)
        L.reconcile_provider_manifest("internshala", [_spec(slug="replacement")], "v2",
                                      now=NOW + 1)
        L.reconcile_provider_manifest("internshala", [_spec(slug="returning")], "v3",
                                      now=NOW + 2)
        active = L.get_due_targets(10, now=NOW + 10 ** 6)
        assert [row["slug"] for row in active] == ["returning"]
        assert active[0]["last_status"] is None

    def test_required_provider_kind_is_validated_before_adoption(self, L):
        with pytest.raises(ValueError, match="missing required kinds"):
            L.reconcile_provider_manifest(
                "internshala", [_spec(kind="jobs")], "v1", now=NOW,
                required_kinds={"jobs", "internships"},
            )


class TestDueSelection:
    def test_only_due_targets_come_back(self, L):
        L.seed_targets([_spec(slug="a"), _spec(slug="b")], now=NOW)
        assert L.get_due_targets(10, now=NOW) == []
        assert len(L.get_due_targets(10, now=NOW + 10 ** 6)) == 2

    def test_limit_bounds_the_tick(self, L):
        L.seed_targets([_spec(slug=f"s{i}") for i in range(20)], now=NOW)
        assert len(L.get_due_targets(3, now=NOW + 10 ** 6)) == 3

    def test_open_provider_does_not_consume_healthy_provider_capacity(self, L):
        from src.registry import health
        L.seed_targets(
            [_spec(source="internshala", slug=f"blocked-{i}") for i in range(4)] +
            [_spec(source="cutshort", slug=f"healthy-{i}") for i in range(2)],
            now=NOW,
        )
        health.record(
            "provider", "internshala", state="open", now=NOW,
            cooldown_until=NOW + 10 ** 7,
        )
        due = L.get_due_targets(2, now=NOW + 10 ** 6)
        assert len(due) == 2
        assert {row["source"] for row in due} == {"cutshort"}

    def test_probe_reserve_samples_discovery_without_taking_over_tick(self, L):
        established = [_spec(slug=f"normal-{i}") for i in range(8)]
        probes = [{**_spec(slug=f"probe-{i}"), "state": "probe"} for i in range(8)]
        L.seed_targets(established + probes, now=NOW)
        due = L.get_due_targets(5, now=NOW + 10 ** 6, probe_reserve=2)
        assert len(due) == 5
        assert sum(t["target_state"] == "probe" for t in due) == 2

    def test_unused_regular_capacity_can_be_filled_by_probes(self, L):
        L.seed_targets([_spec(slug="normal")] + [
            {**_spec(slug=f"probe-{i}"), "state": "probe"} for i in range(5)
        ], now=NOW)
        due = L.get_due_targets(4, now=NOW + 10 ** 6, probe_reserve=1)
        assert len(due) == 4
        assert sum(t["target_state"] == "probe" for t in due) == 3

    def test_soonest_due_first(self, L):
        L.seed_targets([_spec(slug=f"s{i}") for i in range(10)], now=NOW)
        due = L.get_due_targets(10, now=NOW + 10 ** 6)
        assert [t["next_poll_at"] for t in due] == sorted(t["next_poll_at"] for t in due)

    def test_multi_vendor_fairness_prevents_one_backlog_taking_the_tick(self, L):
        specs = [
            _spec(source="cutshort", slug=f"cutshort-{index}") for index in range(8)
        ] + [
            _spec(source="internshala", slug="internshala"),
            _spec(source="unstop", slug="unstop"),
        ]
        L.seed_targets(specs, now=NOW)

        due = L.get_due_targets(
            3, now=NOW + 10 ** 6,
            source=["cutshort", "internshala", "unstop"], fair_by_source=True,
        )

        assert {target["source"] for target in due} == {
            "cutshort", "internshala", "unstop",
        }

    def test_inactive_targets_are_skipped(self, L):
        L.seed_targets([_spec()], now=NOW)
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        L.record_target_results([{"target": t, "ok": True, "rows_seen": 0, "new_rows": 0,
                                  "exhausted": True}], now=NOW)
        assert L.get_due_targets(10, now=NOW + 10 ** 7) == []

    def test_claim_is_exclusive_and_expired_lease_recovers(self, L):
        L.seed_targets([_spec(source="jobspy", kind="indeed", slug="python|India")], now=NOW)
        claim_now = NOW + 10 ** 6
        first = L.claim_due_targets(1, owner="worker-a", now=claim_now,
                                    source="jobspy", provider="indeed", lease_seconds=30)
        assert len(first) == 1
        assert L.claim_due_targets(1, owner="worker-b", now=claim_now,
                                   source="jobspy", provider="indeed") == []
        assert len(L.claim_due_targets(1, owner="worker-b", now=claim_now + 31,
                                       source="jobspy", provider="indeed")) == 1

    def test_direct_provider_claim_is_not_starved_by_phone_prefix(self, L):
        specs = [
            _spec(source="jobspy", kind="linkedin", slug=f"phone-{i}|India")
            for i in range(30)
        ] + [_spec(source="jobspy", kind="indeed", slug="direct|India")]
        L.seed_targets(specs, now=NOW)
        claimed = L.claim_due_targets(1, owner="direct", now=NOW + 10 ** 6,
                                      source="jobspy", provider="indeed")
        assert len(claimed) == 1 and claimed[0]["provider"] == "indeed"

    def test_recording_result_clears_claim(self, L):
        L.seed_targets([_spec(source="jobspy", kind="indeed")], now=NOW)
        target = L.claim_due_targets(1, owner="worker", now=NOW + 10 ** 6,
                                     provider="indeed")[0]
        L.record_target_results([{"target": target, "ok": True, "rows_seen": 1,
                                  "new_rows": 1}], now=NOW + 10 ** 6)
        row = L.get_due_targets(1, now=NOW + 10 ** 7, provider="indeed")[0]
        assert row["lease_owner"] is None and row["lease_until"] is None


class TestTheQueueIsSharedSoFilteringIsMandatory:
    """`listing_targets` holds every listing source at once. An adapter that drains it
    unfiltered takes another adapter's work, fails on it (its fetchers do not know that
    source), and then RECORDS it failed -- backing off a queue it does not own.

    Measured 2026-08-06 on a live run with jobspy seeded: 43 x `unknown listing source:
    'jobspy'` out of niche, and 23 jobspy targets backed off by it.
    """

    def _mixed(self, L):
        L.seed_targets([_spec(source="internshala", slug="it-jobs"),
                        _spec(source="unstop", slug="u"),
                        _spec(source="cutshort", slug="python"),
                        _spec(source="jobspy", kind="linkedin", slug="software engineer|India"),
                        _spec(source="jobspy", kind="indeed", slug="data engineer|Pune, India")],
                       now=NOW)

    def test_a_list_of_sources_is_accepted(self, L):
        self._mixed(L)
        due = L.get_due_targets(10, now=NOW + 10 ** 6,
                                source=["unstop", "internshala", "cutshort"])
        assert {t["source"] for t in due} == {"unstop", "internshala", "cutshort"}
        assert len(due) == 3

    def test_a_single_source_string_still_works(self, L):
        self._mixed(L)
        due = L.get_due_targets(10, now=NOW + 10 ** 6, source="jobspy")
        assert {t["source"] for t in due} == {"jobspy"}
        assert len(due) == 2

    def test_niche_never_receives_a_jobspy_target(self, L):
        """The regression itself. NicheAdapter must ask for its own three, never the table."""
        from src.adapters.niche import NicheAdapter
        self._mixed(L)
        due = L.get_due_targets(10, now=NOW + 10 ** 6, source=NicheAdapter().sources)
        assert due, "niche must still get its own work"
        assert not [t for t in due if t["source"] == "jobspy"]

    def test_unfiltered_still_returns_everything(self, L):
        """Kept deliberately: the unfiltered call is legitimate for metrics and for tests.
        It is passing NO source from an ADAPTER that is the bug."""
        self._mixed(L)
        assert len(L.get_due_targets(10, now=NOW + 10 ** 6)) == 5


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


class TestAStuckRowCannotBlockTheQueue:
    """The failure this guards against was live. A delisted Cutshort job is answered with a 200
    from a /jobs/ listing page, so it can never resolve. The queue was ordered oldest-first, so
    those rows were the oldest, were re-picked on every tick, and consumed the entire per-tick
    detail budget -- meaning no newly discovered job was ever dated and the source would have
    gone quiet with nothing in the logs to show why."""

    def _queue(self, L, n):
        for i in range(n):
            L.mark_seen("cutshort", [(f"h{i}", f"u{i}", "{}")], resolved=False, now=NOW + i)

    def test_failed_rows_fall_behind_fresh_ones(self, L):
        self._queue(L, 3)
        L.note_resolve_failure(["h0"])          # h0 is the OLDEST but has now failed
        order = [r["url_hash"] for r in L.get_unresolved("cutshort", 10)]
        assert order == ["h1", "h2", "h0"], "fewest attempts first, age only as a tiebreak"

    def test_age_still_orders_rows_with_equal_attempts(self, L):
        self._queue(L, 3)
        assert [r["url_hash"] for r in L.get_unresolved("cutshort", 10)] == ["h0", "h1", "h2"]

    def test_attempts_accumulate_and_are_visible_to_the_caller(self, L):
        self._queue(L, 1)
        L.note_resolve_failure(["h0"])
        L.note_resolve_failure(["h0"])
        assert L.get_unresolved("cutshort", 1)[0]["attempts"] == 2

    def test_a_retired_row_leaves_the_queue_for_good(self, L):
        self._queue(L, 2)
        L.retire_unresolved(["h0"], reason="delisted")
        assert [r["url_hash"] for r in L.get_unresolved("cutshort", 10)] == ["h1"]

    def test_a_retired_row_is_still_cached(self, L):
        """Retiring means 'stop trying to date it', not 'forget it' -- otherwise the next
        listing pass rediscovers it as new and queues it all over again."""
        self._queue(L, 1)
        L.retire_unresolved(["h0"])
        assert L.filter_new("cutshort", ["h0"], now=NOW) == set()

    def test_retiring_nothing_is_a_no_op(self, L):
        assert L.retire_unresolved([]) == 0
        assert L.note_resolve_failure([]) == 0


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


class TestRetiringUnlistedSlugs:
    """Removing a slug from the code must also remove its work from the queue. Deleting the
    string alone reclaims nothing: "it-jobs" had grown to 100 discovered pages, a third of the
    whole queue, and every one of them would have kept coming due and kept being fetched."""

    def _seed(self, L, slugs):
        L.seed_targets([_spec(slug=s) for s in slugs], now=NOW)

    def test_a_dropped_slug_is_deactivated(self, L):
        self._seed(L, ["it-jobs", "python-jobs"])
        n = L.retire_unlisted_targets([_spec(slug="python-jobs")], now=NOW)
        assert n == 1
        assert L.count_targets(active_only=True) == 1

    def test_its_discovered_pages_go_too(self, L):
        """The deep pages are the actual cost, and they are not in the seed list at all."""
        self._seed(L, ["it-jobs"])
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        for _ in range(3):
            L.ensure_next_page(t, max_pages=10, now=NOW)
            t = dict(t, page=t["page"] + 1)
        assert L.count_targets(active_only=True) == 4
        L.retire_unlisted_targets([_spec(slug="python-jobs")], now=NOW)
        assert L.count_targets(active_only=True) == 0

    def test_a_kept_slug_is_untouched(self, L):
        self._seed(L, ["python-jobs"])
        L.retire_unlisted_targets([_spec(slug="python-jobs")], now=NOW)
        assert L.count_targets(active_only=True) == 1

    def test_other_sources_are_never_touched(self, L):
        """Scoped to the sources in the spec list, so one source's seeding can never retire
        another's — this table is shared by every aggregator."""
        L.seed_targets([_spec(source="internshala", slug="it-jobs"),
                        _spec(source="cutshort", kind="skill", slug="python")], now=NOW)
        L.retire_unlisted_targets([_spec(source="internshala", slug="python-jobs")], now=NOW)
        rows = L.get_due_targets(10, now=NOW + 10 ** 6)
        assert [r["source"] for r in rows] == ["cutshort"]

    def test_an_empty_spec_list_retires_nothing(self, L):
        """Guard against a bug elsewhere wiping the queue."""
        self._seed(L, ["python-jobs"])
        assert L.retire_unlisted_targets([], now=NOW) == 0
        assert L.count_targets(active_only=True) == 1

    def test_readding_a_slug_revives_it(self, L):
        """INSERT OR IGNORE alone cannot do this: the row still exists with is_active=0, so the
        insert is skipped and the slug would stay dead forever."""
        self._seed(L, ["python-jobs"])
        L.retire_unlisted_targets([_spec(slug="other-jobs")], now=NOW)
        assert L.count_targets(active_only=True) == 0
        L.seed_targets([_spec(slug="python-jobs")], now=NOW)
        assert L.count_targets(active_only=True) == 1
        assert L.count_targets() == 1, "revived, not duplicated"

    def test_reviving_does_not_resurrect_an_exhausted_page(self, L):
        """An exhausted page is past the end of its listing. It has to earn its way back when
        the page before it comes back full, not because someone re-ran seeding."""
        self._seed(L, ["python-jobs"])
        t = L.get_due_targets(1, now=NOW + 10 ** 6)[0]
        L.record_target_results([{"target": t, "ok": True, "rows_seen": 0, "new_rows": 0,
                                  "exhausted": True}], now=NOW)
        assert L.count_targets(active_only=True) == 0
        L.seed_targets([_spec(slug="python-jobs")], now=NOW)
        assert L.count_targets(active_only=True) == 0
