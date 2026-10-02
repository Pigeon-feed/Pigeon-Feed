"""Restart-safe ATS/Workday board page generations."""
import pytest

from src.config import Config
from src.registry import board_scans
from src.registry import db as rdb


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "registry.db"))
    rdb.reset()
    yield
    rdb.reset()


def _insert_ats(now=100):
    conn = rdb.connect()
    conn.execute(
        "INSERT INTO ats_boards(id,ats,slug,company_name,next_poll_at,source) "
        "VALUES('sr:acme','sr','acme','Acme',?,'test')", (now,))
    conn.commit()
    return dict(conn.execute("SELECT * FROM ats_boards WHERE id='sr:acme'").fetchone())


def test_continuation_survives_connection_restart_and_finalizes_once(registry):
    board = _insert_ats()
    scan_id = board_scans.start("ats", board, provider="ats:sr", now=100)
    first = board_scans.claim("ats", 1, owner="one", now=100)[0]
    assert first["continuation"] == {"offset": 0}
    assert board_scans.complete(
        first["work_id"], owner="one",
        result={"outcome": "changed", "page_rows": 100, "india_count": 20,
                "total": 150, "snapshot_members": ["a", "b"], "etag": "v2",
                "validator_scope": "sr:listing:v2", "classification_version": "geo-v1"},
        next_continuation={"offset": 100, "reported_total": 150, "etag": "v2"},
        now=101)

    rdb.reset()  # simulate process restart between pages
    second = board_scans.claim("ats", 1, owner="two", now=102)[0]
    assert second["scan_id"] == scan_id
    assert second["continuation"]["offset"] == 100
    assert board_scans.complete(
        second["work_id"], owner="two",
        result={"outcome": "changed", "page_rows": 50, "india_count": 10,
                "total": 150, "snapshot_members": ["c"], "etag": "v2",
                "validator_scope": "sr:listing:v2", "classification_version": "geo-v1"},
        now=103)

    conn = rdb.connect()
    generation = conn.execute(
        "SELECT * FROM board_scan_generations WHERE scan_id=?", (scan_id,)).fetchone()
    board = conn.execute("SELECT * FROM ats_boards WHERE id='sr:acme'").fetchone()
    assert generation["state"] == "complete"
    assert generation["pages_completed"] == 2 and generation["rows_seen"] == 150
    assert board["total_count"] == 150 and board["india_count"] == 30
    assert board["etag"] == "v2"
    assert str(board["snapshot_fingerprint"]).startswith("sum-v1:")


def _walk(pages, now=100):
    """Complete one generation whose pages hold `pages` rows each; the last one is terminal."""
    board = _insert_ats()
    board_scans.start("ats", board, provider="ats:sr", now=now)
    for index, rows in enumerate(pages):
        work = board_scans.claim("ats", 1, owner="one", now=now + index)[0]
        last = index == len(pages) - 1
        assert board_scans.complete(
            work["work_id"], owner="one",
            result={"outcome": "changed" if rows else "empty", "page_rows": rows,
                    "india_count": rows, "total": 155, "snapshot_members": []},
            next_continuation=None if last else {"offset": index + 1}, now=now + index)
    return rdb.connect().execute(
        "SELECT fetch_outcome,india_count FROM ats_boards WHERE id='sr:acme'").fetchone()


def test_an_empty_last_page_does_not_make_the_board_empty(registry):
    """Taleo states a total of 155 for 142 rows, so the last page of the walk has none."""
    assert tuple(_walk([25, 18, 0])) == ("changed", 43)


def test_a_generation_that_saw_no_row_is_an_empty_board(registry):
    assert tuple(_walk([0])) == ("empty", 0)


def test_failed_page_retries_without_advancing_generation(registry):
    board = _insert_ats()
    scan_id = board_scans.start("ats", board, provider="ats:sr", now=100)
    work = board_scans.claim("ats", 1, owner="one", now=100)[0]
    assert board_scans.retry(
        work["work_id"], owner="one", failure_kind="transient",
        error="timeout", now=100) == "retry_wait"
    assert board_scans.claim("ats", 1, owner="two", now=159) == []
    reclaimed = board_scans.claim("ats", 1, owner="two", now=160)[0]
    assert reclaimed["scan_id"] == scan_id and reclaimed["attempts"] == 1
    state = rdb.connect().execute(
        "SELECT state,pages_completed FROM board_scan_generations WHERE scan_id=?",
        (scan_id,)).fetchone()
    assert tuple(state) == ("active", 0)


def test_deadline_expires_generation_and_never_claims_an_old_page(registry):
    board = _insert_ats()
    scan_id = board_scans.start(
        "ats", board, provider="ats:sr", now=100, deadline_seconds=300)
    assert board_scans.claim("ats", 1, owner="late", now=401) == []
    conn = rdb.connect()
    assert conn.execute(
        "SELECT state FROM board_scan_generations WHERE scan_id=?", (scan_id,)
    ).fetchone()[0] == "incomplete"
    assert conn.execute(
        "SELECT state FROM board_page_work WHERE scan_id=?", (scan_id,)
    ).fetchone()[0] == "dead"


def test_terminal_board_write_failure_is_recovered_on_next_claim(registry, monkeypatch):
    from src.registry import boards
    board = _insert_ats()
    scan_id = board_scans.start("ats", board, provider="smartrecruiters", now=100)
    work = board_scans.claim("ats", 1, owner="one", now=100)[0]
    real_record = boards.record_board_results
    monkeypatch.setattr(
        boards, "record_board_results",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("sqlite busy")))
    with pytest.raises(RuntimeError, match="sqlite busy"):
        board_scans.complete(
            work["work_id"], owner="one",
            result={"outcome": "changed", "page_rows": 1, "india_count": 1,
                    "total": 1, "snapshot_members": ["a"]}, now=101)
    assert rdb.connect().execute(
        "SELECT state FROM board_scan_generations WHERE scan_id=?", (scan_id,)
    ).fetchone()[0] == "finalizing"

    monkeypatch.setattr(boards, "record_board_results", real_record)
    assert board_scans.claim("ats", 1, owner="two", now=102) == []
    assert rdb.connect().execute(
        "SELECT state FROM board_scan_generations WHERE scan_id=?", (scan_id,)
    ).fetchone()[0] == "complete"
