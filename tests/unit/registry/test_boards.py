"""Unit tests for the SQLite board registry (temp-file DB + mongomock catalog)."""
import time
from datetime import datetime, timezone, timedelta

import mongomock
import pytest

from src.config import Config
from src.registry import db as rdb
from src.registry import boards


@pytest.fixture
def reg(tmp_path, monkeypatch):
    """Point the registry at a fresh temp SQLite file per test."""
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "registry.db"))
    rdb.reset()
    yield
    rdb.reset()


def _catalog(docs):
    col = mongomock.MongoClient()["content_pipeline"]["ats_boards"]
    if docs:
        col.insert_many(docs)
    return col


def _ats_doc(_id, has_india=True, is_active=True, checked_days_ago=1):
    return {"_id": _id, "ats": _id.split(":")[0], "slug": _id.split(":")[1],
            "company_name": _id.split(":")[1].title(), "board_url": f"https://x/{_id}",
            "total_count": 10, "india_count": 3 if has_india else 0, "has_india": has_india,
            "is_blocked": False, "is_active": is_active,
            "last_checked_at": datetime.now(timezone.utc) - timedelta(days=checked_days_ago)}


# ---------------------------------------------------------------- bootstrap
def test_bootstrap_populates_when_empty(reg):
    col = _catalog([_ats_doc("gh:stripe"), _ats_doc("lv:acme", has_india=False),
                    _ats_doc("as:dead", is_active=False)])
    n = boards.bootstrap_from_mongo("ats", col)
    assert n == 3
    assert boards.count_boards("ats") == 3


def test_bootstrap_is_idempotent_and_never_clobbers(reg):
    col = _catalog([_ats_doc("gh:stripe")])
    assert boards.bootstrap_from_mongo("ats", col) == 1
    # a later catalog with MORE boards must NOT re-seed (would clobber polling state)
    col.insert_one(_ats_doc("lv:new"))
    assert boards.bootstrap_from_mongo("ats", col) == 0
    assert boards.count_boards("ats") == 1


def test_bootstrap_maps_polling_state(reg):
    col = _catalog([_ats_doc("gh:stripe", has_india=True, checked_days_ago=3),
                    _ats_doc("lv:acme", has_india=False)])
    boards.bootstrap_from_mongo("ats", col)
    conn = rdb.connect()
    stripe = dict(conn.execute("SELECT * FROM ats_boards WHERE id='gh:stripe'").fetchone())
    assert stripe["has_india"] == 1
    assert stripe["last_india_seen"] is not None      # seeded from last_checked_at
    assert stripe["poll_tier"] == "new"               # bootstrap seeds probation; the first scrape sets the HPS queue
    assert stripe["source"] == "migrated"
    acme = dict(conn.execute("SELECT * FROM ats_boards WHERE id='lv:acme'").fetchone())
    assert acme["last_india_seen"] is None            # no India in the catalog
    assert acme["poll_tier"] == "new"                 # legacy false is unknown during recovery
    assert acme["recovery_pending"] == 1


def test_bootstrap_empty_catalog_noop(reg):
    assert boards.bootstrap_from_mongo("ats", _catalog([])) == 0


def test_production_cold_registry_requires_explicit_authorization(reg):
    with pytest.raises(RuntimeError, match="cold_registry_detected"):
        boards.bootstrap_from_mongo(
            "ats", _catalog([_ats_doc("gh:stripe")]), allow_cold_recovery=False,
        )


def test_cold_recovery_release_rate_is_bounded_to_1800_per_hour(reg):
    col = _catalog([_ats_doc(f"gh:{i:04d}") for i in range(1801)])
    boards.bootstrap_from_mongo("ats", col, now=1_800_000_000,
                                allow_cold_recovery=True)
    rows = rdb.connect().execute(
        "SELECT next_poll_at FROM ats_boards WHERE is_active=1 ORDER BY next_poll_at"
    ).fetchall()
    assert rows[0][0] == 1_800_000_000
    assert rows[1799][0] < 1_800_003_600
    assert rows[1800][0] == 1_800_003_600


def test_cold_recovery_interleaves_vendors_instead_of_id_order(reg):
    """Release soak: `_id` order made the first ~3,900 due boards all Ashby (`as:*`), so every
    other ATS vendor waited behind one host."""
    docs = ([_ats_doc(f"as:{i:03d}") for i in range(30)] +
            [_ats_doc(f"gh:{i:03d}") for i in range(10)] +
            [_ats_doc(f"lv:{i:03d}") for i in range(5)])
    boards.bootstrap_from_mongo("ats", _catalog(docs), now=1_800_000_000,
                                allow_cold_recovery=True)
    rows = rdb.connect().execute(
        "SELECT id FROM ats_boards WHERE is_active=1 ORDER BY next_poll_at, id").fetchall()
    first = [row[0].split(":")[0] for row in rows[:9]]
    assert {"as", "gh", "lv"} <= set(first), first
    last = rdb.connect().execute(
        "SELECT MAX(next_poll_at) FROM ats_boards").fetchone()[0]
    assert last < 1_800_000_000 + 45 * 2, "total release rate is unchanged"


def test_count_due_boards_excludes_boards_already_leased(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:a"), _ats_doc("gh:b")]),
                                now=100, allow_cold_recovery=True)
    conn = rdb.connect()
    conn.execute("UPDATE ats_boards SET next_poll_at=0")
    conn.execute("UPDATE ats_boards SET lease_owner='w', lease_until=5000 WHERE id='gh:a'")
    conn.commit()
    assert boards.count_due_boards("ats", now=1000) == 1
    assert boards.count_due_boards("ats", now=6000) == 2


def test_cold_recovery_rejects_more_than_supported_active_boards(reg):
    class OversizedCatalog:
        def count_documents(self, query):
            return 43_201

    with pytest.raises(RuntimeError, match="cold_registry_capacity_exceeded"):
        boards.bootstrap_from_mongo(
            "ats", OversizedCatalog(), allow_cold_recovery=True,
        )


def test_recovery_claims_reserve_capacity_for_regular_work(reg):
    col = _catalog([_ats_doc(f"gh:r{i}") for i in range(8)])
    boards.bootstrap_from_mongo("ats", col, now=100, allow_cold_recovery=True)
    conn = rdb.connect()
    conn.execute("UPDATE ats_boards SET next_poll_at=0")
    conn.execute("UPDATE ats_boards SET recovery_pending=0 WHERE id='gh:r7'")
    conn.commit()
    due = boards.get_due_boards("ats", limit=4, now=1000)
    assert len(due) == 4
    assert sum(row["recovery_pending"] for row in due) == 3


# ---------------------------------------------------------------- due-board reads
def test_get_due_respects_now_cap_and_order(reg):
    boards.bootstrap_from_mongo("ats", _catalog(
        [_ats_doc("gh:a"), _ats_doc("gh:b"), _ats_doc("gh:c")]))
    # bootstrap schedules first poll within the tier window (future); advance now past it
    future = int(time.time()) + 400 * 3600
    due = boards.get_due_boards("ats", limit=2, now=future)
    assert len(due) == 2                                          # cap honored
    nps = [b["next_poll_at"] for b in boards.get_due_boards("ats", limit=10, now=future)]
    assert nps == sorted(nps)                                     # soonest-due first


def test_inactive_boards_not_returned(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("as:dead", is_active=False)]))
    future = int(time.time()) + 400 * 3600
    assert boards.get_due_boards("ats", limit=10, now=future) == []


def test_open_ats_provider_does_not_consume_healthy_provider_capacity(reg):
    from src.registry import health
    boards.bootstrap_from_mongo(
        "ats", _catalog([_ats_doc("gh:blocked"), _ats_doc("lv:healthy")]),
    )
    conn = rdb.connect()
    conn.execute("UPDATE ats_boards SET next_poll_at=0")
    conn.commit()
    health.record(
        "provider", "ats:gh", state="open", now=100, cooldown_until=10_000,
    )
    due = boards.get_due_boards("ats", limit=1, now=1_000)
    assert [row["id"] for row in due] == ["lv:healthy"]


def test_claim_is_exclusive_and_expired_lease_recovers(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:lease")]))
    claim_now = int(time.time()) + 400 * 3600
    first = boards.claim_due_boards("ats", 1, owner="worker-a", now=claim_now,
                                    lease_seconds=30)
    assert [row["id"] for row in first] == ["gh:lease"]
    assert boards.claim_due_boards("ats", 1, owner="worker-b", now=claim_now) == []
    recovered = boards.claim_due_boards("ats", 1, owner="worker-b", now=claim_now + 31)
    assert [row["id"] for row in recovered] == ["gh:lease"]


def test_recording_result_clears_claim(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:lease")]))
    claim_now = int(time.time()) + 400 * 3600
    board = boards.claim_due_boards("ats", 1, owner="worker-a", now=claim_now)[0]
    boards.record_board_results(
        "ats", [{"board": board, "ok": True, "total": 1, "india_count": 1}],
        now=claim_now,
    )
    row = dict(rdb.connect().execute(
        "SELECT lease_owner,lease_until FROM ats_boards WHERE id='gh:lease'"
    ).fetchone())
    assert row == {"lease_owner": None, "lease_until": None}


# ---------------------------------------------------------------- result writes
def test_record_results_updates_state(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:stripe", has_india=False)]))
    future = int(time.time()) + 400 * 3600
    board = boards.get_due_boards("ats", limit=1, now=future)[0]
    written = boards.record_board_results(
        "ats", [{"board": board, "india_count": 5, "total": 12, "ok": True}], now=future)
    assert written == 1
    row = dict(rdb.connect().execute("SELECT * FROM ats_boards WHERE id='gh:stripe'").fetchone())
    assert row["poll_tier"] == "slow"                            # HPS 2 (velocity 1, no prior hiring window) -> slow
    assert row["last_india_seen"] == future
    assert row["india_count"] == 5
    assert row["next_poll_at"] > future                          # rescheduled forward


def test_record_results_empty_is_noop(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:stripe")]))
    assert boards.record_board_results("ats", [], now=int(time.time())) == 0


def test_zappy_frontier_advances_only_on_complete_monotonic_results(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("zp:acme")]))
    conn = rdb.connect()
    conn.execute(
        "UPDATE ats_boards SET zappy_frontier_ms=1000,zappy_frontier_id='b' "
        "WHERE id='zp:acme'"
    )
    conn.commit()
    now = int(time.time()) + 400 * 3600

    def board():
        return dict(conn.execute("SELECT * FROM ats_boards WHERE id='zp:acme'").fetchone())

    boards.record_board_results("ats", [{
        "board": board(), "total": 1, "india_count": 1, "ok": True, "partial": True,
        "zappy_frontier_ms": 2000, "zappy_frontier_id": "z",
    }], now=now)
    assert (board()["zappy_frontier_ms"], board()["zappy_frontier_id"]) == (1000, "b")

    boards.record_board_results("ats", [{
        "board": board(), "total": 1, "india_count": 1, "ok": True,
        "zappy_frontier_ms": 999, "zappy_frontier_id": "z",
    }], now=now + 1)
    assert (board()["zappy_frontier_ms"], board()["zappy_frontier_id"]) == (1000, "b")

    boards.record_board_results("ats", [{
        "board": board(), "total": 1, "india_count": 1, "ok": True,
        "zappy_frontier_ms": 1000, "zappy_frontier_id": "c",
    }], now=now + 2)
    assert (board()["zappy_frontier_ms"], board()["zappy_frontier_id"]) == (1000, "c")


# ---------------------------------------------------------------- BigQuery upsert
def test_upsert_seed_inserts_new_and_preserves_existing(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("gh:stripe", checked_days_ago=3)]))
    before = dict(rdb.connect().execute(
        "SELECT poll_tier, last_india_seen FROM ats_boards WHERE id='gh:stripe'").fetchone())
    res = boards.upsert_seed("ats", [
        {"id": "gh:stripe", "ats": "greenhouse", "slug": "stripe", "company_name": "Stripe Inc"},
        {"id": "lv:brandnew", "ats": "lever", "slug": "brandnew", "has_india": True},
    ])
    assert res == {"new": 1, "updated": 1}
    after = dict(rdb.connect().execute(
        "SELECT poll_tier, last_india_seen, company_name, source FROM ats_boards WHERE id='gh:stripe'").fetchone())
    assert after["poll_tier"] == before["poll_tier"]             # polling state preserved
    assert after["last_india_seen"] == before["last_india_seen"]
    assert after["company_name"] == "Stripe Inc"                 # identity refreshed
    assert after["source"] == "bigquery"
    new = dict(rdb.connect().execute("SELECT * FROM ats_boards WHERE id='lv:brandnew'").fetchone())
    assert new["poll_tier"] == "new" and new["is_active"] == 1


def test_upsert_seed_reactivates_dead_board(reg):
    boards.bootstrap_from_mongo("ats", _catalog([_ats_doc("as:dead", is_active=False)]))
    boards.upsert_seed("ats", [{"id": "as:dead", "ats": "ashby", "slug": "dead"}])
    row = dict(rdb.connect().execute("SELECT * FROM ats_boards WHERE id='as:dead'").fetchone())
    assert row["is_active"] == 1
    assert row["consecutive_failures"] == 0


# ---------------------------------------------------------------- reconcile (auto Mongo -> SQLite sync)
def test_reconcile_noop_when_catalog_unchanged(reg):
    col = _catalog([_ats_doc("gh:a"), _ats_doc("gh:b")])
    boards.bootstrap_from_mongo("ats", col)            # sets the baseline fingerprint
    res = boards.reconcile_from_mongo("ats", col)      # nothing changed -> cheap no-op
    assert res["changed"] is False
    assert res["added"] == 0 and res["retired"] == 0


def test_reconcile_adds_new_boards_as_probation(reg):
    col = _catalog([_ats_doc("gh:a")])
    boards.bootstrap_from_mongo("ats", col)
    col.insert_one(_ats_doc("lv:brandnew", has_india=False))   # BigQuery-style new discovery
    res = boards.reconcile_from_mongo("ats", col)
    assert res["changed"] is True and res["added"] == 1
    assert boards.count_boards("ats") == 2
    row = dict(rdb.connect().execute("SELECT * FROM ats_boards WHERE id='lv:brandnew'").fetchone())
    assert row["poll_tier"] == "new"     # a freshly discovered board is probed, not dormant
    assert row["is_active"] == 1


def test_reconcile_retires_dropped_boards(reg):
    col = _catalog([_ats_doc("gh:a"), _ats_doc("gh:b"), _ats_doc("gh:c")])
    boards.bootstrap_from_mongo("ats", col)
    col.delete_one({"_id": "gh:c"})       # company left the ATS -> gone from the catalog
    res = boards.reconcile_from_mongo("ats", col)
    assert res["changed"] is True and res["retired"] == 1
    row = dict(rdb.connect().execute(
        "SELECT is_active, last_status FROM ats_boards WHERE id='gh:c'").fetchone())
    assert row["is_active"] == 0 and row["last_status"] == "retired"


def test_reconcile_honours_catalog_activation_without_resetting_cadence(reg):
    col = _catalog([_ats_doc("gh:a")])
    boards.bootstrap_from_mongo("ats", col)
    conn = rdb.connect()
    conn.execute("UPDATE ats_boards SET next_poll_at=123456, poll_tier='fast' WHERE id='gh:a'")
    conn.commit()
    col.update_one({"_id": "gh:a"}, {"$set": {"is_active": False}})
    col.database["registry_meta"].insert_one({"_id": "ats_boards_version", "version": 2})
    result = boards.reconcile_from_mongo("ats", col)
    row = dict(conn.execute(
        "SELECT is_active,last_status,next_poll_at,poll_tier FROM ats_boards WHERE id='gh:a'"
    ).fetchone())
    assert result["deactivated"] == 1
    assert row == {"is_active": 0, "last_status": "retired",
                   "next_poll_at": 123456, "poll_tier": "fast"}


def test_reconcile_guards_against_truncated_catalog(reg):
    col = _catalog([_ats_doc(f"gh:{i}") for i in range(10)])
    boards.bootstrap_from_mongo("ats", col)
    col.delete_many({"_id": {"$ne": "gh:0"}})   # a half-written import: only 1 of 10 remain
    res = boards.reconcile_from_mongo("ats", col)
    assert res["retired"] == 0                  # guard refuses to nuke the registry
    active = rdb.connect().execute("SELECT COUNT(*) FROM ats_boards WHERE is_active=1").fetchone()[0]
    assert active == 10


# ---------------------------------------------------------------- misc
def test_unknown_kind_raises(reg):
    with pytest.raises(ValueError):
        boards.count_boards("nonsense")


def test_retry_board_claim_backs_off_one_board_and_releases_its_lease(reg):
    """Fetch-exception backoff for recurring boards: exponential, capped, owner-checked,
    and it never touches the board's health fields."""
    from src.registry import boards
    from src.registry import db as rdb
    conn = rdb.connect()
    conn.execute("INSERT INTO ats_boards(id,ats,slug,next_poll_at,source,lease_owner,lease_until,"
                 "consecutive_failures) VALUES('gh:acme','gh','acme',100,'t','me',999999,0)")
    conn.commit()
    assert boards.retry_board_claim("ats", "gh:acme", owner="someone-else", attempts=1,
                                    now=1000) is None
    assert boards.retry_board_claim("ats", "gh:acme", owner="me", attempts=1, now=1000) == 60
    row = conn.execute("SELECT next_poll_at,lease_owner,consecutive_failures FROM ats_boards "
                       "WHERE id='gh:acme'").fetchone()
    assert tuple(row) == (1060, None, 0)
    conn.execute("UPDATE ats_boards SET lease_owner='me' WHERE id='gh:acme'")
    conn.commit()
    assert boards.retry_board_claim("ats", "gh:acme", owner="me", attempts=3, now=2000) == 240
    conn.execute("UPDATE ats_boards SET lease_owner='me' WHERE id='gh:acme'")
    conn.commit()
    assert boards.retry_board_claim("ats", "gh:acme", owner="me", attempts=30, now=3000) == 3600


# ---------------------------------------------------------------- Workday case duplicates
def _wd_doc(_id, host="amgen.wd1.myworkdayjobs.com", tenant="amgen", site=None,
            is_active=True):
    return {"_id": _id, "host": host, "tenant": tenant,
            "site": site or _id.split("/", 1)[1], "company_name": "Amgen",
            "total_count": 10, "india_count": 2, "has_india": True, "is_blocked": False,
            "is_active": is_active,
            "last_checked_at": datetime.now(timezone.utc) - timedelta(days=1)}


def _wd_state():
    return {row["id"]: (row["is_active"], row["last_status"]) for row in rdb.connect().execute(
        "SELECT id,is_active,last_status FROM workday_boards").fetchall()}


def test_workday_case_duplicates_keep_one_active_board(reg):
    """Soak registry: 49 of 176 Workday rows were the same site in another letter case."""
    col = _catalog([_wd_doc("amgen/Careers"), _wd_doc("amgen/careers"),
                    _wd_doc("other/External", host="other.wd3.myworkdayjobs.com",
                            tenant="other")])
    boards.bootstrap_from_mongo("workday", col, allow_cold_recovery=True)
    state = _wd_state()
    active = [board for board, (on, _s) in state.items() if on and board.startswith("amgen/")]
    assert len(active) == 1
    loser = ({"amgen/Careers", "amgen/careers"} - set(active)).pop()
    assert state[loser] == (0, "duplicate")
    assert state["other/External"][0] == 1
    assert boards.dedupe_workday_case_duplicates() == 0            # idempotent


def test_the_board_with_the_latest_success_is_kept(reg):
    col = _catalog([_wd_doc("amgen/Careers"), _wd_doc("amgen/careers")])
    boards.bootstrap_from_mongo("workday", col, allow_cold_recovery=True)
    conn = rdb.connect()
    conn.execute("UPDATE workday_boards SET is_active=1, last_status=NULL")
    conn.execute("UPDATE workday_boards SET last_success_at=500 WHERE id='amgen/careers'")
    conn.execute("UPDATE workday_boards SET last_success_at=100 WHERE id='amgen/Careers'")
    conn.commit()
    assert boards.dedupe_workday_case_duplicates() == 1
    assert _wd_state()["amgen/careers"] == (1, None)
    assert _wd_state()["amgen/Careers"] == (0, "duplicate")


def test_a_duplicate_takes_over_when_the_kept_board_is_retired(reg):
    col = _catalog([_wd_doc("amgen/Careers"), _wd_doc("amgen/careers")])
    boards.bootstrap_from_mongo("workday", col, allow_cold_recovery=True)
    kept = [board for board, (on, _s) in _wd_state().items() if on][0]
    conn = rdb.connect()
    conn.execute("UPDATE workday_boards SET is_active=0, last_status='retired' WHERE id=?",
                 (kept,))
    conn.commit()
    boards.dedupe_workday_case_duplicates()
    survivor = ({"amgen/Careers", "amgen/careers"} - {kept}).pop()
    assert _wd_state()[survivor][0] == 1
    recovery = conn.execute("SELECT recovery_pending FROM workday_boards WHERE id=?",
                            (survivor,)).fetchone()[0]
    assert recovery == 1


def test_different_sites_or_tenants_are_not_duplicates(reg):
    col = _catalog([_wd_doc("amgen/Careers"), _wd_doc("amgen/External"),
                    _wd_doc("amgenx/Careers", tenant="amgenx")])
    boards.bootstrap_from_mongo("workday", col, allow_cold_recovery=True)
    assert all(on for on, _status in _wd_state().values())


def test_reconcile_never_reactivates_a_duplicate_and_runs_on_an_unchanged_catalog(reg):
    col = _catalog([_wd_doc("amgen/Careers"), _wd_doc("amgen/careers")])
    boards.bootstrap_from_mongo("workday", col, allow_cold_recovery=True)
    # A warm registry from before this fix: both copies active again.
    conn = rdb.connect()
    conn.execute("UPDATE workday_boards SET is_active=1, last_status=NULL")
    conn.commit()
    unchanged = boards.reconcile_from_mongo("workday", col)
    assert unchanged["changed"] is False and unchanged["duplicates"] == 1
    col.insert_one(_wd_doc("new/External", host="new.wd1.myworkdayjobs.com", tenant="new"))
    changed = boards.reconcile_from_mongo("workday", col)
    assert changed["changed"] is True and changed["duplicates"] == 0
    amgen = [on for board, (on, _s) in _wd_state().items() if board.startswith("amgen/")]
    assert sorted(amgen) == [0, 1]
