"""WorkdayAdapter: per-board failure isolation + case-variant tenant collapse."""
import pytest
from unittest.mock import patch
from datetime import datetime, timezone

from src.adapters.workday import WorkdayAdapter
from src.sources.workday import WorkdayFetchResult


@pytest.fixture(autouse=True)
def _isolated_detail_registry(tmp_path, monkeypatch):
    """A completed detail debt is intentionally durable; tests must not share that cache."""
    from src.config import Config
    from src.registry import db as rdb
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "workday.db"), raising=False)
    rdb.reset()
    yield
    rdb.reset()


def _board(i, host="acme.wd1.myworkdayjobs.com", tenant="acme", site="external"):
    return {"id": f"{tenant}/{site}", "host": host, "tenant": tenant, "site": site,
            "company_name": f"Acme{i}"}


def _jobs(n, prefix="u"):
    return [{"title": "Software Engineer", "location": "Pune, India",
             "url": f"https://x/{prefix}{i}", "posted": "Posted 3 Hours Ago",
             "_externalPath": f"/job/{prefix}{i}"} for i in range(n)]


class TestPerBoardIsolation:
    """list(ex.map(...)) re-raises, so one throwing board used to discard every board's jobs
    AND skip record_board_results -- losing the whole run's polling state."""

    def _run(self, fetch_side_effect, boards):
        recorded = {}

        def rec(kind, results, now=None):
            recorded["results"] = results
            return len(results)

        with patch("src.registry.boards.get_due_boards", return_value=boards), \
             patch("src.registry.boards.record_board_results", side_effect=rec), \
             patch("src.sources.workday._fetch", side_effect=fetch_side_effect), \
             patch("src.sources.workday.fetch_workday_jd_detail", return_value={
                 "published": datetime.now(timezone.utc).isoformat(),
                 "role_evidence_raw": "Build software services.",
                 "role_evidence_source": "workday_description"}), \
             patch("src.adapters.workday._thread_session", return_value=None):
            out = WorkdayAdapter(max_boards=len(boards)).fetch()
        return out, recorded.get("results", [])

    def test_one_throwing_board_does_not_kill_the_run(self):
        boards = [_board(i, tenant=f"t{i}") for i in range(5)]

        def side(sess, host, tenant, site, pages=3):
            if tenant == "t2":
                raise RuntimeError("degenerate payload")
            return _jobs(2, prefix=tenant), 2

        out, results = self._run(side, boards)
        assert len(results) == 5, "every board must still get its polling state recorded"
        assert sum(1 for r in results if r["ok"]) == 4
        assert len(out) == 8, "the 4 healthy boards' jobs must survive"

    def test_thrower_after_the_network_call_is_caught(self):
        # an absurd relative date used to raise OverflowError OUTSIDE the old try block
        boards = [_board(i, tenant=f"t{i}") for i in range(3)]

        def side(sess, host, tenant, site, pages=3):
            j = _jobs(1, prefix=tenant)
            j[0]["posted"] = "Posted 999999999 Days Ago"
            return j, 1

        out, results = self._run(side, boards)
        assert len(results) == 3
        assert len(out) == 3, "job is kept; only its date is unknown"
        assert all(r.published is not None for r in out), \
            "the preliminary clock is never stored; detail supplies final source truth"


class TestCaseVariantCollapse:
    """The catalog carries amat/external AND amat/External for the same tenant (49 of 176).
    The API is case-insensitive, but the site path goes into every job URL -- so the two
    rows emit DIFFERENT urls for the same posting and slip past url-identity dedup."""

    def _run(self, boards):
        recorded, fetched = {}, []

        def rec(kind, results, now=None):
            recorded["results"] = results
            return len(results)

        def side(sess, host, tenant, site, pages=3):
            fetched.append((host, tenant, site))
            return _jobs(3, prefix=tenant), 3

        with patch("src.registry.boards.get_due_boards", return_value=boards), \
             patch("src.registry.boards.record_board_results", side_effect=rec), \
             patch("src.sources.workday._fetch", side_effect=side), \
             patch("src.sources.workday.fetch_workday_jd_detail", return_value={
                 "published": datetime.now(timezone.utc).isoformat(),
                 "role_evidence_raw": "Build software services.",
                 "role_evidence_source": "workday_description"}), \
             patch("src.adapters.workday._thread_session", return_value=None):
            out = WorkdayAdapter(max_boards=len(boards)).fetch()
        return out, recorded.get("results", []), fetched

    def test_same_tenant_is_fetched_once(self):
        boards = [_board(0, tenant="amat", site="external"),
                  _board(1, tenant="amat", site="External")]
        out, results, fetched = self._run(boards)
        assert len(fetched) == 1, f"tenant fetched {len(fetched)}x -- duplicate HTTP work"
        assert len(out) == 3, "jobs must not be emitted twice under differing-case urls"

    def test_every_row_still_gets_its_state_recorded(self):
        # skipping a row entirely would leave it permanently due
        boards = [_board(0, tenant="amat", site="external"),
                  _board(1, tenant="amat", site="External")]
        _out, results, _f = self._run(boards)
        assert len(results) == 2
        assert {r["board"]["site"] for r in results} == {"external", "External"}
        assert all(r["ok"] and r["india_count"] == 3 for r in results), \
            "both rows need the same tier signal, or their cadences diverge"

    def test_distinct_tenants_are_not_collapsed(self):
        boards = [_board(0, host="a.x.com", tenant="a", site="external"),
                  _board(1, host="b.x.com", tenant="b", site="external")]
        out, results, fetched = self._run(boards)
        assert len(fetched) == 2 and len(results) == 2 and len(out) == 6


def test_scan_adapter_fetches_one_page_and_persists_the_next_offset(monkeypatch):
    import time
    from src.registry import board_scans
    from src.registry import db as rdb

    board = _board(0)
    conn = rdb.connect()
    conn.execute(
        "INSERT INTO workday_boards(id,host,tenant,site,company_name,next_poll_at,source) "
        "VALUES(?,?,?,?,?,0,'test')",
        (board["id"], board["host"], board["tenant"], board["site"],
         board["company_name"]))
    conn.commit()
    board = dict(conn.execute(
        "SELECT * FROM workday_boards WHERE id=?", (board["id"],)).fetchone())
    now = int(time.time())
    board_scans.start("workday", board, provider="workday", now=now)
    work = board_scans.claim("workday", 1, owner="worker", now=now)[0]
    calls = []

    def one_page(session, host, tenant, site, *, offset=0, search="India"):
        calls.append(offset)
        return WorkdayFetchResult(
            _jobs(20), 45, "changed", None, next_offset=20,
            terminal=False, page_rows=20)

    monkeypatch.setattr("src.sources.workday.fetch_workday_page", one_page)
    monkeypatch.setattr("src.adapters.workday._thread_session", lambda: None)
    monkeypatch.setattr(
        "src.database.db.Database.filter_detail_candidates", lambda self, rows: set())

    adapter = WorkdayAdapter(
        claimed_scan_work=work, claim_owner="worker", drain_details=False)
    assert adapter.fetch() == []
    adapter.commit({})
    assert calls == [0]
    next_work = board_scans.claim("workday", 1, owner="next", now=now + 1)[0]
    assert next_work["continuation"] == {"offset": 20}
    assert conn.execute(
        "SELECT pages_completed FROM board_scan_generations WHERE scan_id=?",
        (work["scan_id"],)).fetchone()[0] == 1
