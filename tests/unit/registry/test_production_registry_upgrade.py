"""The current code must start on the registry.db that production has today.

Every earlier registry test built its tables with the current DDL, so a migration bug that
only hits an old file (becfa70 skipped the ats_boards columns) passed all tests and would have
crash-looped the first production start.
"""
import sqlite3
from pathlib import Path

from src.config import Config
from src.registry import boards
from src.registry import db as rdb

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "registry_schema_production_3e22024.sql"


def _production_registry(path, ats_rows):
    conn = sqlite3.connect(path)
    conn.executescript(FIXTURE.read_text(encoding="utf-8"))
    conn.executemany(
        "INSERT INTO ats_boards (id, ats, slug, is_active, next_poll_at, poll_tier) "
        "VALUES (?, ?, ?, 1, 0, 'normal')", ats_rows)
    conn.execute(
        "INSERT INTO workday_boards (id, host, tenant, site, is_active, next_poll_at) "
        "VALUES ('wd:acme', 'acme.wd3.myworkdayjobs.com', 'acme', 'ext', 1, 0)")
    conn.commit()
    conn.close()


def _open(tmp_path, monkeypatch, ats_rows):
    path = tmp_path / "registry.db"
    _production_registry(str(path), ats_rows)
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(path), raising=False)
    rdb.reset()
    return rdb.connect()


def test_production_registry_upgrades_and_boards_can_be_claimed(tmp_path, monkeypatch):
    conn = _open(tmp_path, monkeypatch, [("gh:acme", "greenhouse", "acme")])
    for table in ("ats_boards", "workday_boards"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        assert {"recovery_pending", "first_observed_at", "lease_owner", "lease_until",
                "classification_version", "health_state"} <= columns, table
    ats_columns = {row[1] for row in conn.execute("PRAGMA table_info(ats_boards)")}
    assert {"zappy_frontier_ms", "zappy_frontier_id"} <= ats_columns
    # Existing boards are kept, not re-created.
    assert conn.execute("SELECT COUNT(*) FROM ats_boards").fetchone()[0] == 1
    # The startup path must be usable once the recovery visit is due.
    conn.execute("UPDATE ats_boards SET next_poll_at=0")
    conn.commit()
    claimed = boards.claim_due_boards("ats", 5, owner="test")
    assert [row["id"] for row in claimed] == ["gh:acme"]
    rdb.reset()


def test_bootstrap_is_idempotent_on_an_upgraded_registry(tmp_path, monkeypatch):
    _open(tmp_path, monkeypatch, [("gh:acme", "greenhouse", "acme")])
    rdb.reset()
    conn = rdb.connect()          # second start on the already-upgraded file
    assert conn.execute("SELECT COUNT(*) FROM ats_boards").fetchone()[0] == 1
    rdb.reset()


def test_first_warm_start_interleaves_vendors(tmp_path, monkeypatch):
    rows = [(f"as:{i:03d}", "ashby", f"a{i}") for i in range(30)]
    rows += [(f"gh:{i:03d}", "greenhouse", f"g{i}") for i in range(10)]
    conn = _open(tmp_path, monkeypatch, rows)
    due = [row[0] for row in conn.execute(
        "SELECT id FROM ats_boards WHERE recovery_pending=1 ORDER BY next_poll_at, id")]
    assert len(due) == 40
    # Greenhouse starts in the first handful, not after all 30 Ashby boards.
    assert any(board.startswith("gh:") for board in due[:3])
    first_gh = due.index("gh:000")
    last_gh = max(i for i, board in enumerate(due) if board.startswith("gh:"))
    assert first_gh < 3 and last_gh < 39
    rdb.reset()
