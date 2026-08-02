"""NicheAdapter: per-source health verdicts, classification signal, and scheduler misfire.

A niche run has no per-item poll state to fall back on (unlike the ATS/Workday registry), so
two things have to be true: a dead source must be VISIBLE, and a totally dead run must be a real
failure the circuit breaker can count.
"""
from datetime import datetime, timezone

import pytest
from unittest.mock import patch

from src.adapters.niche import NicheAdapter
from src.sources.niche import SourceUnreachable


def _row(i=1, src="unstop", **kw):
    d = {"title": f"Backend Engineer {i}", "url": f"https://x/{src}/{i}", "company": "Acme",
         "location": "Bangalore", "exp": None, "published": "2026-07-20T10:00:00Z",
         "extra": "Python Django", "src": src}
    d.update(kw)
    return d


def _run(fetchers, sources=None):
    """Run the adapter with a stubbed FETCHERS table. Each entry is a callable or an exception."""
    def _table():
        out = {}
        for name, val in fetchers.items():
            if isinstance(val, BaseException):
                def raiser(*_a, _e=val, **_k):
                    raise _e
                out[name] = raiser
            else:
                out[name] = lambda *_a, _v=val, **_k: _v
        return out

    with patch("src.sources.niche.FETCHERS", _table()), \
         patch("src.sources.niche._session", return_value=object()):
        return NicheAdapter(sources=sources or list(fetchers)).fetch()


class TestHealthVerdicts:
    def test_one_dead_source_does_not_lose_the_others(self):
        out = _run({"unstop": SourceUnreachable("unstop"),
                    "cutshort": [_row(1, src="cutshort")],
                    "internshala": [_row(2, src="internshala")]})
        assert len(out) == 2, "the healthy sources must still deliver their jobs"

    def test_all_sources_dead_raises_so_the_breaker_counts_it(self):
        """Swallowing a total outage let run_source record ok=True; the circuit breaker never
        tripped and the only signal was the much-later zero-fetch alert."""
        with pytest.raises(RuntimeError, match="all niche sources failed"):
            _run({"unstop": SourceUnreachable("unstop"),
                  "cutshort": SourceUnreachable("cutshort"),
                  "internshala": RuntimeError("boom")})

    def test_a_source_that_answers_with_zero_rows_is_healthy(self):
        """Empty is not unreachable -- an empty day must not look like an outage."""
        out = _run({"unstop": [], "cutshort": [], "internshala": []})
        assert out == []

    def test_unexpected_exception_is_isolated_not_fatal(self):
        out = _run({"unstop": ValueError("degenerate payload"),
                    "cutshort": [_row(1, src="cutshort")]})
        assert len(out) == 1

    def test_dead_source_is_logged_and_counted(self):
        with patch("src.adapters.niche.metrics") as m, \
             patch("src.adapters.niche.logger") as log:
            _run({"unstop": SourceUnreachable("unstop"), "cutshort": [_row(1, src="cutshort")]})
        labels = [c.args for c in m.source_runs.labels.call_args_list]
        assert ("niche:unstop", "unreachable") in labels
        assert ("niche:cutshort", "ok") in labels
        events = [k["extra"].get("event") for _a, k in log.warning.call_args_list if "extra" in k]
        assert "niche_source_failed" in events


class TestRawJobMapping:
    def test_extra_is_carried_for_classification(self):
        """source_scoped is now False, so `extra` is the ONLY thing that keeps a tech job whose
        title alone reads as ambiguous."""
        out = _run({"unstop": [_row(1, extra="VLSI Engineer Layout Design")]})
        assert out[0].extra == "VLSI Engineer Layout Design"

    def test_adapter_is_not_source_scoped(self):
        assert NicheAdapter.source_scoped is False

    def test_published_is_parsed_to_a_real_datetime(self):
        out = _run({"unstop": [_row(1, published="2026-07-29 00:38:24 GMT+0530")]})
        assert out[0].published == datetime(2026, 7, 28, 19, 8, 24, tzinfo=timezone.utc)

    def test_unparseable_date_stays_none_never_now(self):
        out = _run({"unstop": [_row(1, published="whenever")]})
        assert out[0].published is None

    def test_source_and_tag_are_set(self):
        out = _run({"internshala": [_row(1, src="internshala")]})
        assert out[0].source == "internshala.com" and out[0].source_tag == "niche:internshala"

    def test_duplicate_urls_across_sources_collapse(self):
        dup = "https://same/job/1"
        out = _run({"unstop": [_row(1, url=dup)], "cutshort": [_row(2, src="cutshort", url=dup)]})
        assert len(out) == 1

    def test_rows_missing_title_or_url_are_skipped(self):
        out = _run({"unstop": [_row(1), _row(2, title=""), _row(3, url=""), None, "junk"]})
        assert len(out) == 1

    def test_extra_is_truncated(self):
        out = _run({"unstop": [_row(1, extra="x" * 900)]})
        assert len(out[0].extra) == 400


class TestClassificationOutcome:
    """The point of dropping source_scoped: the classifier must now judge on real signal."""

    def test_non_tech_title_is_dropped_without_the_blanket_trust(self):
        from src.pipeline.categorize import classify_category
        assert classify_category("Telecalling Executive", extra="Customer Support",
                                 source_scoped=False) is None

    def test_telecalling_now_drops_even_under_the_blanket_trust(self):
        """This title used to be KEPT and relabelled software engineering whenever the source was
        trusted, because neither "telecalling" (NON_TECH_RE only had "telecaller") nor "customer
        support" was in the vocabulary. Both are now, and a named non-tech match outranks the
        source's say-so -- so the drop no longer depends on source_scoped being False."""
        from src.pipeline.categorize import classify_category
        assert classify_category("Telecalling Executive", extra="Customer Support",
                                 source_scoped=True) is None

    def test_blanket_trust_still_keeps_junk_the_vocabulary_cannot_name(self):
        """...which is why source_scoped had to go rather than just growing the blocklist. No
        wordlist covers every non-tech role Unstop carries; "Personal Assistant" was one of the
        measured examples and nothing in the rules disqualifies it."""
        from src.pipeline.categorize import classify_category
        title, extra = "Personal Assistant", "Scheduling Calendar Management"
        assert classify_category(title, extra=extra, source_scoped=False) is None
        assert classify_category(title, extra=extra,
                                 source_scoped=True) == "software engineering and development"

    def test_extra_rescues_a_real_tech_job_the_title_alone_would_lose(self):
        from src.pipeline.categorize import classify_category
        title = "Application Development Internship"
        assert classify_category(title, extra="Software Development Debugging",
                                 source_scoped=False) is not None


class TestDepth:
    def test_fresh_run_does_not_shorten_the_walk(self):
        """Depth is bounded by the config rails, not by `fresh` -- a shallow read cannot see a
        new posting at all on these unsorted listings."""
        assert NicheAdapter(fresh=True)._depth("unstop") == {}
        assert NicheAdapter(fresh=True)._depth("internshala") == {}

    def test_deep_backfill_skips_the_cutshort_date_pass(self):
        assert NicheAdapter(fresh=False)._depth("cutshort") == {"detail_budget": 0}

    def test_fresh_run_keeps_the_cutshort_date_budget(self):
        assert NicheAdapter(fresh=True)._depth("cutshort") == {}


class TestSchedulerMisfire:
    """ATS/Workday can lose a tick harmlessly -- next_poll_at in SQLite is the durable schedule.
    Niche has no such state: the tick IS the fetch, so APScheduler's 1-second default grace
    silently dropped whole windows whenever the 3-worker pool was busy."""

    def test_every_source_tolerates_a_real_delay(self):
        from src.orchestrator import SOURCES, misfire_grace_seconds
        for spec in SOURCES:
            grace = misfire_grace_seconds(spec)
            assert grace >= 1800, \
                f"{spec.name}: {grace}s grace is too tight to survive a busy 3-worker pool"

    def test_niche_grace_is_its_full_two_hour_cadence(self):
        from src.orchestrator import SOURCES_BY_NAME, misfire_grace_seconds
        assert misfire_grace_seconds(SOURCES_BY_NAME["niche"]) == 7200

    def test_grace_scales_with_the_knob(self, monkeypatch):
        from src import orchestrator
        from src.orchestrator import SOURCES_BY_NAME, misfire_grace_seconds
        monkeypatch.setattr(orchestrator.Config, "SOURCE_MISFIRE_GRACE_CYCLES", 2.0, raising=False)
        assert misfire_grace_seconds(SOURCES_BY_NAME["niche"]) == 14400

    def test_grace_never_drops_below_one_second(self, monkeypatch):
        from src import orchestrator
        from src.orchestrator import SOURCES_BY_NAME, misfire_grace_seconds
        monkeypatch.setattr(orchestrator.Config, "SOURCE_MISFIRE_GRACE_CYCLES", 0.0, raising=False)
        assert misfire_grace_seconds(SOURCES_BY_NAME["niche"]) == 1

    def test_main_actually_passes_the_grace_to_add_job(self):
        """The formula being right is useless if main.py doesn't wire it in.

        Read as text rather than imported: importing main pulls in the delivery/enrichment
        workers, and CI has no Mongo.
        """
        from pathlib import Path
        src = (Path(__file__).resolve().parents[3] / "main.py").read_text(encoding="utf-8")
        assert "misfire_grace_seconds(spec)" in src, "main.py must use the shared helper"
        assert "misfire_grace_time=grace" in src, "the grace must reach add_job"
        assert "coalesce=True" in src, "a backlog must collapse into one run"
