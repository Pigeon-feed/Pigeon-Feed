"""Terminal dispatcher history is retained briefly, then removed in bounded batches."""
from src.config import Config
from src.registry import db as rdb
from src.registry import work_purge


DAY = 86400


def _reg(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "registry.db"))
    rdb.reset()
    return rdb.connect()


def _scan(reg, generation, state, updated_at):
    reg.execute(
        "INSERT INTO scan_generations(generation_id,root_target_id,provider,scheduled_at,"
        "deadline_at,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (generation, f"target-{generation}", "indeed", 100, 200, state, 100, updated_at),
    )


def _scan_work(reg, work, generation, state, updated_at, page=0):
    reg.execute(
        "INSERT INTO scan_work(work_id,generation_id,provider,page_index,continuation,state,"
        "next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (work, generation, "indeed", page, "{}", state, 100, 100, updated_at),
    )


def test_old_terminal_rows_go_but_recent_active_and_active_generation_history_stay(
        tmp_path, monkeypatch):
    reg = _reg(tmp_path, monkeypatch)
    now = 1_800_000_000
    old, recent = now - 3 * DAY, now - 3600
    for generation, state, age in (
        ("g-old", "complete", old), ("g-recent", "complete", recent),
        ("g-active", "active", old),
    ):
        _scan(reg, generation, state, age)
    _scan_work(reg, "w-old", "g-old", "complete", old)
    _scan_work(reg, "w-recent", "g-recent", "complete", recent)
    # A completed page from a still-running sweep is deliberately retained.
    _scan_work(reg, "w-active-history", "g-active", "complete", old)
    _scan_work(reg, "w-active", "g-active", "pending", old, page=1)
    reg.execute(
        "INSERT INTO board_scan_generations(scan_id,kind,board_id,provider,board_payload,"
        "state,scheduled_at,deadline_at,created_at,updated_at) VALUES"
        "('s-old','ats','b1','greenhouse','{}','complete',100,200,100,?)"
        ",('s-active','ats','b2','greenhouse','{}','active',100,200,100,?)",
        (old, old),
    )
    reg.execute(
        "INSERT INTO board_page_work(work_id,scan_id,page_index,continuation,state,"
        "next_attempt_at,created_at,updated_at) VALUES"
        "('p-old','s-old',0,'{}','dead',100,100,?)"
        ",('p-active-history','s-active',0,'{}','complete',100,100,?)"
        ",('p-active','s-active',1,'{}','pending',100,100,?)",
        (old, old, old),
    )
    reg.commit()

    result = work_purge.purge_finished_work(now=now)
    assert {key: result[key] for key in (
        "scan_work", "board_page_work", "scan_generations", "board_scan_generations")
    } == {
        "scan_work": 1, "board_page_work": 1,
        "scan_generations": 1, "board_scan_generations": 1,
    }
    assert result["total"] == 4 and result["hit_limit"] is False
    assert [row[0] for row in reg.execute(
        "SELECT work_id FROM scan_work ORDER BY 1")] == [
        "w-active", "w-active-history", "w-recent",
    ]
    assert [row[0] for row in reg.execute(
        "SELECT work_id FROM board_page_work ORDER BY 1")] == [
        "p-active", "p-active-history",
    ]


def test_parent_waits_for_a_recent_child(tmp_path, monkeypatch):
    reg = _reg(tmp_path, monkeypatch)
    now = 1_800_000_000
    old = now - 3 * DAY
    _scan(reg, "g", "complete", old)
    _scan_work(reg, "w", "g", "complete", now - 3600)
    reg.commit()
    assert work_purge.purge_finished_work(now=now)["scan_generations"] == 0
    assert reg.execute("SELECT COUNT(*) FROM scan_generations").fetchone()[0] == 1


def test_run_stops_at_the_total_row_cap(tmp_path, monkeypatch):
    reg = _reg(tmp_path, monkeypatch)
    now = 1_800_000_000
    old = now - 3 * DAY
    _scan(reg, "g", "complete", old)
    for index in range(3):
        _scan_work(reg, f"w{index}", "g", "dead", old, page=index)
    reg.commit()
    deleted = work_purge.purge_finished_work(now=now, batch_limit=2, row_limit=2)
    assert deleted["scan_work"] == 2
    assert deleted["total"] == 2 and deleted["hit_limit"] is True
    assert deleted["scan_generations"] == 0
    assert reg.execute("SELECT COUNT(*) FROM scan_work").fetchone()[0] == 1
