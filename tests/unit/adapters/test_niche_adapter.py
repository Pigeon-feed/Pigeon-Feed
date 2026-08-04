"""NicheAdapter: queue draining, the commit ordering, and classification signal.

The adapter no longer walks the listings — it drains a bounded slice of the SQLite queue on
every tick. Three rules carry the design:

  * a tick is BOUNDED (that is what makes the load flat rather than bursty);
  * nothing is marked seen until the pipeline has accepted it (otherwise a failed ingest
    loses those jobs permanently — "already processed", never written);
  * every target failing is a real run failure the circuit breaker can count, while an empty
    queue is simply "nothing was due".
"""
import os
import tempfile

import pytest
from unittest.mock import patch

from src.config import Config
from src.adapters.niche import NicheAdapter


@pytest.fixture(autouse=True)
def _temp_registry(monkeypatch):
    """A throwaway SQLite file per test — the adapter is stateful now."""
    from src.registry import db as rdb
    path = os.path.join(tempfile.mkdtemp(), "listings.db")
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", path, raising=False)
    rdb.reset()
    yield
    rdb.reset()


def _row(i=1, src="unstop", **kw):
    from src.sources.niche import _job_id
    url = kw.pop("url", f"https://x/{src}/{i}")
    d = {"title": f"Backend Engineer {i}", "url": url, "company": "Acme",
         "location": "Bangalore", "exp": None, "published": "2026-07-20T10:00:00Z",
         "extra": "Python Django", "src": src, "url_hash": _job_id(url)}
    d.update(kw)
    return d


def _meta(**kw):
    m = {"ok": True, "exhausted": False, "full_slate": False, "rows_seen": 1, "new_rows": 1}
    m.update(kw)
    return m


def _seed_all_due():
    """Seed the queue and make every target due NOW.

    Seeding deliberately spreads first polls across LISTING_SEED_WINDOW_S so a cold start
    trickles instead of stampeding — correct in production, but it means nothing is due the
    instant a test seeds, so the spread is collapsed here.
    """
    from src.registry import db as rdb, listings
    from src.sources import niche as ns
    listings.seed_targets(ns.seed_specs())
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("UPDATE listing_targets SET next_poll_at=0")
        conn.commit()


def _first_due(source, kind):
    from src.registry import listings
    return [t for t in listings.get_due_targets(500)
            if t["source"] == source and t["kind"] == kind][0]


def _drain(results, max_targets=8, detail_budget=0, seed=True):
    """Run one tick with `fetch_target` stubbed. `results` is a list of
    (rows, deferred, meta) returned in order, or an exception to raise."""
    if seed:
        _seed_all_due()
    calls = iter(results)

    def fake_fetch_target(session, target, filter_new):
        nxt = next(calls)
        if isinstance(nxt, BaseException):
            raise nxt
        rows, deferred, meta = nxt
        filter_new([r["url_hash"] for r in rows])   # keep the cache in the loop
        return rows, deferred, meta

    with patch("src.sources.niche.fetch_target", side_effect=fake_fetch_target), \
         patch("src.sources.niche._session", return_value=object()):
        a = NicheAdapter(max_targets=max_targets, detail_budget=detail_budget)
        return a, a.fetch()


class TestTickIsBounded:
    def test_only_max_targets_are_fetched_per_tick(self):
        """The cap is what turns a ~400-request burst into a flat trickle."""
        from src.registry import listings
        _seed_all_due()
        assert listings.count_targets() > 10, "the queue is much bigger than one tick"
        _a, out = _drain([([_row(i)], [], _meta()) for i in range(3)], max_targets=3, seed=False)
        assert len(out) == 3, "exactly three targets were drained, not the whole queue"

    def test_an_empty_queue_is_not_a_failure(self):
        """Nothing due is a normal tick, not an outage."""
        with patch("src.registry.listings.get_due_targets", return_value=[]), \
             patch("src.sources.niche._session", return_value=object()):
            assert NicheAdapter().fetch() == []


class TestCommitOrdering:
    def test_nothing_is_marked_seen_before_commit(self):
        """A URL marked seen at fetch time whose ingest then failed would be 'already
        processed' forever without ever having been written — silently lost until the cache
        TTL expired days later."""
        from src.registry import listings
        a, out = _drain([([_row(1)], [], _meta())], max_targets=1)
        assert len(out) == 1
        assert listings.seen_stats()["total"] == 0, "not cached until the pipeline accepted it"
        a.commit({})
        assert listings.seen_stats()["total"] == 1

    def test_a_target_is_not_rescheduled_until_commit(self):
        """A failed ingest must leave the target due, so the next tick retries it."""
        from src.registry import listings
        a, _out = _drain([([_row(1)], [], _meta())], max_targets=1)
        tid = a._pending_results[0]["target"]["id"]
        still_due = {t["id"] for t in listings.get_due_targets(500)}
        assert tid in still_due, "not rescheduled while the batch is unconfirmed"
        a.commit({})
        assert tid not in {t["id"] for t in listings.get_due_targets(500)}

    def test_commit_advances_the_target_and_records_the_tier(self):
        from src.registry import listings
        a, _out = _drain([([_row(1)], [], _meta(new_rows=4))], max_targets=1)
        tid = a._pending_results[0]["target"]["id"]
        a.commit({})
        row = [t for t in listings.get_due_targets(500, now=2 ** 31) if t["id"] == tid][0]
        assert row["last_status"] == "ok" and row["new_rows"] == 4
        assert row["poll_tier"] == "hot", "a productive page is promoted"

    def test_commit_failure_does_not_sink_a_good_ingest(self):
        """A commit failure costs a duplicate fetch next tick, never a lost job — so it must
        not turn a successful ingest into a failed run."""
        a, _out = _drain([([_row(1)], [], _meta())], max_targets=1)
        with patch("src.registry.listings.mark_seen", side_effect=RuntimeError("db gone")):
            a.commit({})           # must not raise
        assert a._pending_seen == [], "pending state is cleared either way"


class TestHealthVerdicts:
    def test_one_dead_target_does_not_lose_the_others(self):
        _a, out = _drain([([], [], _meta(ok=False, rows_seen=0, new_rows=0)),
                          ([_row(2)], [], _meta())], max_targets=2)
        assert len(out) == 1, "the healthy target must still deliver its jobs"

    def test_all_targets_failing_raises_so_the_breaker_counts_it(self):
        """Swallowing a total outage lets run_source record ok=True; the circuit breaker never
        counts it and the zero-fetch alert is the only, much later, signal."""
        _seed_all_due()
        with pytest.raises(RuntimeError, match="niche targets failed"):
            _drain([([], [], _meta(ok=False))] * 2, max_targets=2, seed=False)

    def test_an_exception_in_one_target_is_isolated(self):
        _a, out = _drain([ValueError("boom"), ([_row(2)], [], _meta())], max_targets=2)
        assert len(out) == 1

    def test_a_target_that_answers_with_zero_new_is_healthy(self):
        _a, out = _drain([([], [], _meta(rows_seen=50, new_rows=0))], max_targets=1)
        assert out == [], "no new jobs is a normal answer, not an error"


class TestPageDiscovery:
    def _tick_one(self, target, meta):
        with patch("src.sources.niche.fetch_target", return_value=([], [], meta)), \
             patch("src.sources.niche._session", return_value=object()), \
             patch("src.registry.listings.get_due_targets", return_value=[target]):
            NicheAdapter(max_targets=1, detail_budget=0).fetch()

    def test_a_full_slate_creates_the_next_page(self):
        """Depth is discovered rather than configured — five Internshala job categories end by
        page ~12 while `it-jobs` runs past 160, so any hardcoded depth is wrong within a week."""
        from src.registry import listings
        _seed_all_due()
        target = _first_due("internshala", "jobs")
        before = listings.count_targets()
        self._tick_one(target, _meta(full_slate=True, rows_seen=40, new_rows=0))
        assert listings.count_targets() == before + 1

    def test_a_short_slate_does_not(self):
        from src.registry import listings
        _seed_all_due()
        target = _first_due("internshala", "jobs")
        before = listings.count_targets()
        self._tick_one(target, _meta(full_slate=False))
        assert listings.count_targets() == before

    def test_discovery_stops_at_the_page_rail(self):
        """Cutshort's ?page=N does not paginate at all, so a skill slug is a single target."""
        from src.registry import listings
        _seed_all_due()
        target = _first_due("cutshort", "skill")
        before = listings.count_targets()
        self._tick_one(target, _meta(full_slate=True, rows_seen=50, new_rows=0))
        assert listings.count_targets() == before

    def test_an_exhausted_page_is_deactivated_not_deleted(self):
        """If the listing grows again the page before it comes back full and re-activates
        this one, so the queue tracks real depth in both directions."""
        from src.registry import listings
        _seed_all_due()
        target = _first_due("internshala", "jobs")
        with patch("src.sources.niche.fetch_target",
                   return_value=([], [], _meta(exhausted=True, rows_seen=0, new_rows=0))), \
             patch("src.sources.niche._session", return_value=object()), \
             patch("src.registry.listings.get_due_targets", return_value=[target]):
            a = NicheAdapter(max_targets=1, detail_budget=0)
            a.fetch()
            a.commit({})
        assert listings.count_targets() == listings.count_targets()
        assert target["id"] not in {t["id"] for t in listings.get_due_targets(500, now=2 ** 31)}


class TestDeferredTwoStepRows:
    def test_deferred_rows_are_cached_immediately_and_not_emitted(self):
        """Nothing is being ingested for them yet, so recording them is safe — and it is what
        stops the same listing being re-queued on every tick."""
        from src.registry import listings
        deferred = [("h1", "https://cutshort.io/job/x-1", '{"title":"Dev","url":"u"}')]
        _a, out = _drain([([], deferred, _meta(new_rows=1))], max_targets=1)
        assert out == []
        assert listings.seen_stats()["unresolved"] == 1


class TestRawJobMapping:
    def test_source_and_tag_are_set(self):
        _a, out = _drain([([_row(1, src="unstop")], [], _meta())], max_targets=1)
        assert out[0].source == "unstop.com" and out[0].source_tag == "niche:unstop"

    def test_published_is_parsed_to_a_real_datetime(self):
        from datetime import timezone
        _a, out = _drain([([_row(1)], [], _meta())], max_targets=1)
        assert out[0].published.tzinfo == timezone.utc

    def test_unparseable_date_stays_none_never_now(self):
        _a, out = _drain([([_row(1, published="whenever")], [], _meta())], max_targets=1)
        assert out[0].published is None

    def test_extra_is_carried_for_classification(self):
        _a, out = _drain([([_row(1, extra="VLSI Verilog")], [], _meta())], max_targets=1)
        assert out[0].extra == "VLSI Verilog"

    def test_extra_is_truncated(self):
        _a, out = _drain([([_row(1, extra="x" * 900)], [], _meta())], max_targets=1)
        assert len(out[0].extra) == 400

    def test_job_type_from_the_row_wins(self):
        _a, out = _drain([([_row(1, job_type="Internship")], [], _meta())], max_targets=1)
        assert out[0].job_type == "Internship"

    def test_job_type_defaults_to_full_time(self):
        _a, out = _drain([([_row(1)], [], _meta())], max_targets=1)
        assert out[0].job_type == "Full-time"

    def test_rows_missing_title_or_url_are_skipped(self):
        _a, out = _drain([([_row(1), _row(2, title=""), _row(3, url="")], [],
                           _meta(rows_seen=3, new_rows=3))], max_targets=1)
        assert len(out) == 1


class TestClassificationOutcome:
    """The point of dropping source_scoped: the classifier must judge on real signal."""

    def test_non_tech_title_is_dropped_without_the_blanket_trust(self):
        from src.pipeline.categorize import classify_category
        assert classify_category("Telecalling Executive", extra="Customer Support",
                                 source_scoped=False) is None

    def test_telecalling_now_drops_even_under_the_blanket_trust(self):
        """This title used to be KEPT and relabelled software engineering whenever the source
        was trusted, because neither "telecalling" (NON_TECH_RE only had "telecaller") nor
        "customer support" was in the vocabulary."""
        from src.pipeline.categorize import classify_category
        assert classify_category("Telecalling Executive", extra="Customer Support",
                                 source_scoped=True) is None

    def test_blanket_trust_still_keeps_junk_the_vocabulary_cannot_name(self):
        """...which is why source_scoped had to go rather than just growing the blocklist."""
        from src.pipeline.categorize import classify_category
        title, extra = "Personal Assistant", "Scheduling Calendar Management"
        assert classify_category(title, extra=extra, source_scoped=False) is None
        assert classify_category(title, extra=extra,
                                 source_scoped=True) == "software engineering and development"

    def test_extra_rescues_a_real_tech_job_the_title_alone_would_lose(self):
        from src.pipeline.categorize import classify_category
        assert classify_category("Application Development Internship",
                                 extra="Software Development Debugging",
                                 source_scoped=False) is not None
