"""Registry robustness: retirement race, per-row seeding, falsy-zero counts, ids-only diff."""
import mongomock
import pytest

from src.registry import boards, db as rdb


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.setattr(rdb, "_conn", None, raising=False)
    monkeypatch.setenv("REGISTRY_DB_PATH", str(tmp_path / "reg.db"))
    from src.config import Config
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "reg.db"), raising=False)
    rdb._conn = None
    rdb.connect()
    yield
    rdb._conn = None


def _col(docs):
    c = mongomock.MongoClient().db.ats_boards
    if docs:
        c.insert_many(docs)
    return c


def _doc(i, **kw):
    d = {"_id": f"gh:c{i}", "ats": "greenhouse", "slug": f"c{i}", "has_india": True}
    d.update(kw)
    return d


class TestRetirementBeatsInFlightResult:
    """reconcile and the source runs are separate scheduler jobs on a shared 3-worker pool,
    so a run can hold a board that reconcile retires mid-fetch."""

    def test_retired_board_is_not_resurrected(self, reg):
        col = _col([_doc(1), _doc(2)])
        boards.bootstrap_from_mongo("ats", col)
        due = boards.get_due_boards("ats", limit=10, now=2 ** 31)
        assert len(due) == 2
        board = due[0]

        col.delete_one({"_id": board["id"]})                 # catalog drops it
        col.database["registry_meta"].delete_many({})
        boards.reconcile_from_mongo("ats", col)              # -> retired

        conn = rdb.connect()
        row = conn.execute("SELECT is_active, last_status FROM ats_boards WHERE id=?",
                           (board["id"],)).fetchone()
        assert row["is_active"] == 0 and row["last_status"] == "retired"

        # the in-flight run now reports its (successful) result for that same board
        boards.record_board_results("ats", [
            {"board": board, "raws": [], "india_count": 5, "total": 10, "ok": True}])

        row = conn.execute("SELECT is_active, last_status FROM ats_boards WHERE id=?",
                           (board["id"],)).fetchone()
        assert row["is_active"] == 0, "a retired board must stay retired"
        assert row["last_status"] == "retired"

    def test_live_boards_in_the_same_batch_still_update(self, reg):
        col = _col([_doc(1), _doc(2)])
        boards.bootstrap_from_mongo("ats", col)
        due = boards.get_due_boards("ats", limit=10, now=2 ** 31)
        retired, live = due[0], due[1]

        col.delete_one({"_id": retired["id"]})
        col.database["registry_meta"].delete_many({})
        boards.reconcile_from_mongo("ats", col)

        boards.record_board_results("ats", [
            {"board": retired, "raws": [], "india_count": 5, "total": 10, "ok": True},
            {"board": live, "raws": [], "india_count": 7, "total": 12, "ok": True}])

        conn = rdb.connect()
        r = conn.execute("SELECT is_active FROM ats_boards WHERE id=?", (retired["id"],)).fetchone()
        l = conn.execute("SELECT is_active, india_count FROM ats_boards WHERE id=?",
                         (live["id"],)).fetchone()
        assert r["is_active"] == 0, "retired stays retired"
        assert l["is_active"] == 1 and l["india_count"] == 7, "the guard must not block live rows"


class TestFalsyZeroCounts:
    def test_real_zero_total_count_is_not_replaced(self):
        row = boards._mongo_to_row("ats", {"_id": "gh:a", "total_count": 0, "total": 500}, 0)
        assert row["total_count"] == 0, "a genuine 0 was being overwritten by `total`"

    def test_missing_total_count_falls_back(self):
        row = boards._mongo_to_row("ats", {"_id": "gh:a", "total": 500}, 0)
        assert row["total_count"] == 500

    def test_neither_present_is_zero(self):
        assert boards._mongo_to_row("ats", {"_id": "gh:a"}, 0)["total_count"] == 0


class TestSeedRowIsolation:
    def test_one_bad_row_does_not_lose_the_good_ones_or_the_updates(self, reg):
        boards.upsert_seed("ats", [{"id": "gh:live", "ats": "greenhouse", "slug": "live"}])
        conn = rdb.connect()
        conn.execute("UPDATE ats_boards SET is_active=0 WHERE id='gh:live'")
        conn.commit()

        # a row whose id is an un-storable type would abort the whole executemany batch,
        # rolling back the reactivating UPDATE applied earlier in the same call
        res = boards.upsert_seed("ats", [
            {"id": "gh:live", "ats": "greenhouse", "slug": "live"},   # UPDATE (reactivates)
            {"id": "gh:good", "ats": "greenhouse", "slug": "good"},   # INSERT
            {"id": {"unstorable": "dict"}, "ats": "greenhouse", "slug": "bad"},
        ])
        row = conn.execute("SELECT is_active FROM ats_boards WHERE id='gh:live'").fetchone()
        assert row["is_active"] == 1, "the prior UPDATE was rolled back by the bad row"
        assert conn.execute("SELECT COUNT(*) FROM ats_boards WHERE id='gh:good'").fetchone()[0] == 1
        assert res["new"] == 1, "only the rows that actually inserted should be counted"


class TestReconcileDiffStillCorrect:
    """The ids-only projection must not change reconcile's behaviour."""

    def test_adds_new_boards(self, reg):
        col = _col([_doc(1)])
        boards.bootstrap_from_mongo("ats", col)
        col.insert_many([_doc(2), _doc(3)])
        col.database["registry_meta"].delete_many({})
        res = boards.reconcile_from_mongo("ats", col)
        assert res["added"] == 2 and res["mongo_total"] == 3
        assert boards.count_boards("ats") == 3

    def test_new_boards_keep_their_full_document_fields(self, reg):
        col = _col([_doc(1)])
        boards.bootstrap_from_mongo("ats", col)
        col.insert_one(_doc(9, company_name="Niner", board_url="https://x/9"))
        col.database["registry_meta"].delete_many({})
        boards.reconcile_from_mongo("ats", col)
        row = rdb.connect().execute(
            "SELECT company_name, board_url, slug FROM ats_boards WHERE id='gh:c9'").fetchone()
        assert row["company_name"] == "Niner", "full docs must be fetched for NEW ids"
        assert row["board_url"] == "https://x/9" and row["slug"] == "c9"

    def test_retires_removed_boards(self, reg):
        col = _col([_doc(i) for i in range(6)])
        boards.bootstrap_from_mongo("ats", col)
        col.delete_one({"_id": "gh:c0"})
        col.database["registry_meta"].delete_many({})
        res = boards.reconcile_from_mongo("ats", col)
        assert res["retired"] == 1

    def test_unchanged_catalog_is_a_cheap_no_op(self, reg):
        col = _col([_doc(1), _doc(2)])
        boards.bootstrap_from_mongo("ats", col)
        boards.reconcile_from_mongo("ats", col)
        assert boards.reconcile_from_mongo("ats", col)["changed"] is False


class TestReconcileCapacityAdmission:
    def test_over_capacity_candidate_is_rejected_before_any_mutation(
            self, reg, monkeypatch):
        monkeypatch.setattr(boards, "RECOVERY_MAX_ACTIVE_BOARDS", 2)
        col = _col([_doc(1), _doc(2)])
        boards.bootstrap_from_mongo("ats", col)
        conn = rdb.connect()
        conn.execute(
            "UPDATE ats_boards SET poll_tier='fast', next_poll_at=12345 "
            "WHERE id='gh:c1'"
        )
        conn.commit()
        fingerprint_before = boards._meta_get(boards._fp_key("ats"))

        # This candidate also edits retained identity and retires an existing row.  Capacity
        # rejection must prevent all three mutation types, not merely skip the new insert.
        col.update_one({"_id": "gh:c1"}, {"$set": {"company_name": "Changed"}})
        col.update_one({"_id": "gh:c2"}, {"$set": {"is_active": False}})
        col.insert_many([_doc(3), _doc(4)])
        col.database["registry_meta"].insert_one(
            {"_id": "ats_boards_version", "version": "too-large"}
        )

        result = boards.reconcile_from_mongo("ats", col, now=999)

        assert result["status"] == "rejected_capacity"
        assert result["candidate_active"] == 3
        assert result["active_limit"] == 2
        assert boards.count_boards("ats") == 2
        retained = dict(conn.execute(
            "SELECT company_name,poll_tier,next_poll_at,is_active FROM ats_boards "
            "WHERE id='gh:c1'"
        ).fetchone())
        deactivated = dict(conn.execute(
            "SELECT is_active,last_status FROM ats_boards WHERE id='gh:c2'"
        ).fetchone())
        assert retained == {"company_name": None, "poll_tier": "fast",
                            "next_poll_at": 12345, "is_active": 1}
        assert deactivated == {"is_active": 1, "last_status": None}
        assert boards._meta_get(boards._fp_key("ats")) == fingerprint_before

    def test_candidate_at_capacity_is_adopted(self, reg, monkeypatch):
        monkeypatch.setattr(boards, "RECOVERY_MAX_ACTIVE_BOARDS", 2)
        col = _col([_doc(1)])
        boards.bootstrap_from_mongo("ats", col)
        col.insert_one(_doc(2))
        col.database["registry_meta"].insert_one(
            {"_id": "ats_boards_version", "version": "at-limit"}
        )

        result = boards.reconcile_from_mongo("ats", col)

        assert result["changed"] is True
        assert result["added"] == 1
        assert boards.count_boards("ats") == 2


class TestTechHeavyIsRecomputedNotGuessed:
    """_hps_from_board used `poll_tier == "fast"` as a stand-in for tech_heavy, which is
    circular (the tier is derived from the HPS it feeds). tech_heavy flips the resulting
    queue in 26 of 36 (india_count, age) state combinations, so a genuinely tech-heavy board
    that had decayed to `medium` lost the bonus on every 304 and kept decaying."""

    def _hps(self, india, total, tier, age_days=1):
        import time
        from src.registry.tiering import _hps_from_board
        now = int(time.time())
        return _hps_from_board({"india_count": india, "total_count": total,
                                "poll_tier": tier, "last_india_seen": now - age_days * 86400}, now)

    def test_tech_heavy_board_not_penalised_for_its_current_tier(self):
        # 10 India of 20 total = 50% tech-heavy; the stored tier must not change the answer
        assert self._hps(10, 20, "medium") == self._hps(10, 20, "fast")

    def test_thin_board_does_not_get_a_free_bonus_from_being_fast(self):
        # 1 India of 100 = not tech-heavy, even though it currently sits in `fast`
        assert self._hps(1, 100, "fast") == self._hps(1, 100, "slow")

    def test_ratio_threshold_respected(self):
        heavy = self._hps(10, 20, "slow")     # 50% -> tech_heavy
        thin = self._hps(10, 200, "slow")     # 5%  -> not
        assert heavy >= thin

    def test_missing_counts_do_not_raise(self):
        assert self._hps(0, 0, "new") >= 1
