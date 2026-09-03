"""OracleAdapter: the India+tech gate, per-board failure isolation, and gate accounting.

The adapter is the layer that decides which postings the pipeline ever sees, so the tests
that matter are about what it REJECTS and what it survives, not about happy-path plumbing.
"""
from unittest.mock import patch

from src.adapters.oracle import OracleAdapter


def _board(i, host="pod.fa.us2.oraclecloud.com", site="CX_1"):
    return {"id": f"{host}/{site}", "host": host, "site": site, "company_name": f"Acme{i}"}


def _jobs(n, prefix="u", loc="Pune, India", title="Software Engineer"):
    return [{"id": f"{prefix}{i}", "title": title, "location": loc,
             "url": f"https://pod.fa.us2.oraclecloud.com/x/{prefix}{i}",
             "posted": "2026-08-28", "job_type": "Full-time", "short": ""}
            for i in range(n)]


def _run(fetch_side_effect, boards, jds=None, resolve="300000000000001"):
    """Drive OracleAdapter.fetch() with every outbound call stubbed.

    `resolve` MUST be stubbed by default. The adapter resolves each tenant's location facet
    before fetching, so leaving it live makes every test in this file issue a real request to
    a fake host and wait out the 30s timeout — the suite hangs rather than fails, which is the
    worse outcome. Tests that care about resolution pass their own value (or patch it).
    """
    recorded = {}

    def rec(kind, results, now=None):
        recorded["kind"] = kind
        recorded["results"] = results
        return len(results)

    with patch("src.registry.boards.get_due_boards", return_value=boards), \
         patch("src.registry.boards.record_board_results", side_effect=rec), \
         patch("src.registry.boards.count_due_boards", return_value=len(boards)), \
         patch("src.sources.oracle.resolve_location_id", return_value=resolve), \
         patch("src.sources.oracle.fetch", side_effect=fetch_side_effect), \
         patch("src.sources.oracle.fetch_jds", side_effect=jds or (lambda *a, **k: None)):
        out = OracleAdapter(max_boards=len(boards)).fetch()
    return out, recorded


class TestPerBoardIsolation:
    """`list(ex.map(...))` re-raises, so one throwing board would discard EVERY board's jobs
    and skip record_board_results -- losing the run's polling state. Guardrail #2."""

    def test_one_throwing_board_does_not_kill_the_run(self):
        boards = [_board(i, host=f"h{i}.oraclecloud.com") for i in range(5)]

        def side(host, site, pages=3, location_id=None):
            if host == "h2.oraclecloud.com":
                raise RuntimeError("degenerate payload")
            return _jobs(2, prefix=host), 2

        out, rec = _run(side, boards)
        assert len(rec["results"]) == 5, "every board still records its polling state"
        assert sum(1 for r in rec["results"] if r["ok"]) == 4
        assert len(out) == 8, "the 4 healthy boards' jobs must survive"

    def test_unreachable_board_is_recorded_as_a_failure(self):
        from src.sources.oracle import BoardUnreachable

        def side(host, site, pages=3, location_id=None):
            raise BoardUnreachable("no page could be fetched")

        out, rec = _run(side, [_board(0)])
        assert out == []
        assert rec["results"][0]["ok"] is False

    def test_results_are_recorded_under_the_oracle_kind(self):
        out, rec = _run(lambda *a, **k: (_jobs(1), 1), [_board(0)])
        assert rec["kind"] == "oracle"


class TestGate:
    def test_non_india_postings_are_dropped(self):
        out, _ = _run(lambda *a, **k: (_jobs(3, loc="Austin, TX, United States"), 3), [_board(0)])
        assert out == []

    def test_non_tech_postings_are_dropped(self):
        out, _ = _run(lambda *a, **k: (_jobs(3, title="Dental Hygienist"), 3), [_board(0)])
        assert out == []

    def test_india_tech_postings_survive_with_their_date(self):
        from datetime import datetime, timezone
        out, _ = _run(lambda *a, **k: (_jobs(2), 2), [_board(0)])
        assert len(out) == 2
        assert out[0].published == datetime(2026, 8, 28, tzinfo=timezone.utc)
        assert out[0].source == "oraclecloud.com"

    def test_the_gate_still_runs_even_when_the_server_scoped_to_india(self):
        """The location facet is an optimisation, not a guarantee. A tenant with the facet
        disabled must not silently ship the whole world."""
        out, _ = _run(lambda *a, **k: (_jobs(2, loc="Berlin, Germany"), 2), [_board(0)])
        assert out == []

    def test_gate_rejections_are_counted(self):
        """Without this the supply funnel starts half-way through: `fetched` begins AFTER the
        two filters that reject most of a global board."""
        seen = {}

        def record_gate(source, platform, seen_, not_india, not_tech):
            seen.update(source=source, platform=platform, seen=seen_,
                        not_india=not_india, not_tech=not_tech)

        rows = (_jobs(2) + _jobs(3, prefix="us", loc="Austin, TX, United States")
                + _jobs(1, prefix="nt", title="Dental Hygienist"))
        with patch("src.metrics.record_gate",
                   side_effect=lambda s, p, seen, not_india, not_tech:
                   record_gate(s, p, seen, not_india, not_tech)):
            _run(lambda *a, **k: (rows, len(rows)), [_board(0)])
        assert seen["source"] == "oracle"
        assert seen["seen"] == 6
        assert seen["not_india"] == 3
        assert seen["not_tech"] == 1


class TestDedup:
    def test_the_same_url_from_two_boards_is_emitted_once(self):
        boards = [_board(0), _board(1)]

        def side(host, site, pages=3, location_id=None):
            return _jobs(2), 2          # identical urls on both boards

        out, _ = _run(side, boards)
        assert len({j.url for j in out}) == len(out) == 2


class TestConfig:
    def test_max_boards_zero_fetches_nothing(self):
        """`is not None`, not `or`: max_boards=0 means "no boards", not "use the default"."""
        with patch("src.registry.boards.get_due_boards", return_value=[]) as g, \
             patch("src.registry.boards.count_due_boards", return_value=0):
            assert OracleAdapter(max_boards=0).fetch() == []
        assert g.call_args.kwargs["limit"] == 0

    def test_the_resolved_per_tenant_id_is_passed_through(self):
        seen = {}

        def side(host, site, pages=3, location_id=None):
            seen["location_id"] = location_id
            return [], 0

        _run(side, [_board(0)], resolve="999")
        assert seen["location_id"] == "999"

    def test_an_unresolvable_tenant_fetches_unscoped_rather_than_empty(self):
        """The bug this guards: a wrong/missing id returns an empty board, which is recorded
        as `ok, india_count=0` — a clean health record — so the board quietly goes dormant.
        Unscoped costs more requests and returns the same jobs."""
        seen = {}

        def side(host, site, pages=3, location_id=None):
            seen["location_id"] = location_id
            return _jobs(2), 2

        out, _ = _run(side, [_board(0)], resolve=None)
        assert seen["location_id"] is None
        assert len(out) == 2

    def test_a_throwing_resolver_falls_back_instead_of_failing_the_board(self):
        def side(host, site, pages=3, location_id=None):
            return _jobs(1), 1

        with patch("src.sources.oracle.resolve_location_id",
                   side_effect=RuntimeError("facet lookup blew up")):
            out, rec = _run(side, [_board(0)])
        assert len(out) == 1
        assert rec["results"][0]["ok"] is True
