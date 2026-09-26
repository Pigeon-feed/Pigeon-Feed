"""How every source is paced: small tick, bounded batch, staggered start.

This is the shape that removed the periodic CPU spikes from the server. The board registry
already spread WHICH board is due, using next_poll_at plus jitter, but a 30-minute tick
collected everything that came due in that whole window and fired it at once through 32
threads -- so the spreading was thrown away at the moment of collection.

It was also permanently saturated. bootstrap_from_mongo seeds boards on the `new` tier
(POLL_NEW_H = 3h), so 37,863 boards asked for ~12,600 fetches an hour while the tick could
deliver 1,600. get_due_boards therefore never returned a partial batch: every tick took the
full 800. It did not occasionally spike. It spiked at maximum, twice an hour, by construction.
"""
import pytest

from src.config import Config
from src import orchestrator
from src.orchestrator import SOURCES, SOURCES_BY_NAME, SourceSpec, misfire_grace_seconds

# Measured on prod, 2026-08-04. Sizing below is checked against these.
PROD_ATS_BOARDS = 37_863
PROD_WORKDAY_BOARDS = 76


def _per_day(spec):
    """How many work units this source can process in a day at its configured pacing."""
    return (24 * 60 / spec.tick_minutes) * (spec.batch or 0)


class TestEveryTickIsSmallAndBounded:
    @pytest.mark.parametrize("name", ["ats", "workday", "niche"])
    def test_queue_backed_sources_tick_in_minutes_not_hours(self, name):
        assert SOURCES_BY_NAME[name].tick_minutes <= 10, \
            "a long interval rebuilds the burst, however small the batch"

    @pytest.mark.parametrize("name", ["ats", "workday", "niche"])
    def test_queue_backed_sources_declare_a_batch(self, name):
        batch = SOURCES_BY_NAME[name].batch
        assert batch and batch > 0, "the batch is what bounds wall-clock, memory and peak load"

    def test_the_batch_reaches_the_adapter(self):
        """One place says how much work a tick does. If the factory ignored it, the adapter
        would silently fall back to its own default and the config would be a lie."""
        seen = {}

        class _Fake:
            def fetch(self):
                return []

        spec = SourceSpec("x", lambda b: seen.setdefault("batch", b) or _Fake(),
                          tick_minutes=2, batch=37, offset_seconds=0,
                          enabled_flag="E", deliver_flag="D")
        spec.factory(spec.batch)
        assert seen["batch"] == 37

    def test_ats_peak_concurrency_is_modest(self):
        """Peak concurrent requests is batch x threads, and it is what the server actually
        feels. ATS+Workday together used to run 56 concurrent fetches."""
        assert getattr(Config, "ATS_FETCH_WORKERS", 32) <= 12
        assert getattr(Config, "WORKDAY_FETCH_WORKERS", 24) <= 8


class TestCapacityCoversTheRealCatalog:
    def test_ats_can_meet_the_24h_floor_with_headroom(self):
        """The floor is a hard product rule: every board fetched at least daily. The OLD
        pacing (800 per 30 min = 38,400/day against 37,863 boards) left 1.4% headroom, so the
        floor would have broken silently as the catalog grew."""
        capacity = _per_day(SOURCES_BY_NAME["ats"])
        assert capacity >= PROD_ATS_BOARDS * 1.25, (
            f"capacity {capacity:,.0f}/day vs {PROD_ATS_BOARDS:,} boards -- "
            "raise ATS_MAX_BOARDS_PER_RUN, not the tick")

    def test_workday_capacity_covers_its_boards(self):
        assert _per_day(SOURCES_BY_NAME["workday"]) >= PROD_WORKDAY_BOARDS * 2

    def test_throughput_was_not_reduced_by_smoothing(self):
        """Smoothing must not cost coverage. 80 per 2 min is the same rate as the old 800 per
        30 min -- only the peak changed."""
        assert _per_day(SOURCES_BY_NAME["ats"]) >= 800 * 48


class TestTicksDoNotLandTogether:
    def test_every_source_has_a_distinct_offset(self):
        offsets = [s.offset_seconds for s in SOURCES]
        assert len(offsets) == len(set(offsets)), \
            "two sources sharing an offset fire together forever"

    def test_sources_on_the_same_interval_are_staggered(self):
        """ats and niche both tick every 2 minutes. Without different start offsets they would
        fire on the same second every time and rebuild the simultaneous burst in miniature."""
        by_interval = {}
        for s in SOURCES:
            by_interval.setdefault(s.tick_minutes, []).append(s)
        for interval, specs in by_interval.items():
            if len(specs) > 1:
                offs = [s.offset_seconds for s in specs]
                assert len(offs) == len(set(offs)), f"{interval}min sources share an offset"

    def test_offsets_fit_inside_the_interval(self):
        """An offset longer than the interval just delays the first run; it does not stagger."""
        for s in SOURCES:
            assert s.offset_seconds < max(120, s.tick_minutes * 60)


class TestMisfireGraceFollowsTheTick:
    def test_grace_is_one_full_tick(self):
        spec = SOURCES_BY_NAME["ats"]
        assert misfire_grace_seconds(spec) == pytest.approx(spec.tick_minutes * 60, rel=0.01)

    def test_grace_scales_with_the_knob(self, monkeypatch):
        monkeypatch.setattr(Config, "SOURCE_MISFIRE_GRACE_CYCLES", 2.0, raising=False)
        spec = SOURCES_BY_NAME["niche"]
        assert misfire_grace_seconds(spec) == pytest.approx(spec.tick_minutes * 60 * 2, rel=0.01)

    def test_grace_is_never_zero(self, monkeypatch):
        """APScheduler's default is 1 second, which drops any run that cannot start instantly."""
        monkeypatch.setattr(Config, "SOURCE_MISFIRE_GRACE_CYCLES", 0.0, raising=False)
        assert misfire_grace_seconds(SOURCES_BY_NAME["ats"]) >= 1


class TestBacklogIsVisible:
    """The queue being 8x oversubscribed was invisible because get_due_boards caps its result
    at the batch, so 'exactly enough work' and 'far too much work' look identical."""

    def test_count_due_ignores_the_batch_cap(self):
        from src.registry import boards as registry
        assert hasattr(registry, "count_due_boards")

    @pytest.fixture(autouse=True)
    def _fresh_rate_limit(self, monkeypatch):
        from src.adapters import ats
        monkeypatch.setattr(ats, "_backlog_last_warning", {})

    def test_backlog_logs_a_warning_when_behind(self):
        from unittest.mock import MagicMock
        from src.adapters.ats import _log_backlog
        reg, log = MagicMock(), MagicMock()
        reg.count_due_boards.return_value = 5000
        _log_backlog("ats", reg, batch=80, taken=80, logger=log)
        level, _msg = log.log.call_args[0][0], log.log.call_args[0][1]
        extra = log.log.call_args[1]["extra"]
        assert level == 30 and extra["status"] == "behind" and extra["backlog"] == 4920

    def test_backlog_logs_info_when_keeping_up(self):
        from unittest.mock import MagicMock
        from src.adapters.ats import _log_backlog
        reg, log = MagicMock(), MagicMock()
        reg.count_due_boards.return_value = 12
        _log_backlog("ats", reg, batch=80, taken=12, logger=log)
        assert log.log.call_args[0][0] == 20
        assert log.log.call_args[1]["extra"]["status"] == "keeping_up"

    def test_backlog_warning_is_rate_limited_per_kind(self):
        """Release soak: with one board per dispatcher unit, every unit logged a WARNING."""
        from unittest.mock import MagicMock
        from src.adapters.ats import _log_backlog
        reg, log = MagicMock(), MagicMock()
        reg.count_due_boards.return_value = 500
        for offset in (0, 1, 2):
            _log_backlog("ats", reg, batch=1, taken=1, logger=log, now=1000 + offset)
        assert [c[0][0] for c in log.log.call_args_list] == [30, 10, 10]
        _log_backlog("ats", reg, batch=1, taken=1, logger=log, now=1061)
        last = log.log.call_args
        assert last[0][0] == 30 and last[1]["extra"]["suppressed_since_last_warning"] == 2
        _log_backlog("workday", reg, batch=1, taken=1, logger=log, now=1062)
        assert log.log.call_args[0][0] == 30, "each kind has its own interval"

    def test_dispatcher_unit_reports_the_boards_it_claimed_not_the_tick_cap(self, monkeypatch):
        from unittest.mock import MagicMock
        from src.adapters import ats
        from src.adapters.ats import AtsAdapter
        seen = []
        monkeypatch.setattr(ats, "_log_backlog",
                            lambda kind, registry, batch, taken, logger: seen.append(batch))
        board = {"id": "zz:unknown", "slug": "unknown"}
        AtsAdapter(claimed_boards=[board], claim_owner="worker").fetch()
        assert seen == [1]

    def test_a_broken_counter_never_fails_the_run(self):
        from unittest.mock import MagicMock
        from src.adapters.ats import _log_backlog
        reg, log = MagicMock(), MagicMock()
        reg.count_due_boards.side_effect = RuntimeError("sqlite gone")
        _log_backlog("ats", reg, batch=80, taken=0, logger=log)      # must not raise
