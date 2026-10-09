import pytest
from prometheus_client import REGISTRY

from src import metrics
from src.config import Config
from src.registry import db as rdb
from src.registry import snapshot


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "registry.db"))
    rdb.reset()
    yield rdb.connect()
    rdb.reset()


def test_never_polled_target_uses_true_due_age(reg):
    reg.execute(
        "INSERT INTO listing_targets(id,source,kind,slug,next_poll_at,last_checked_at,provider) "
        "VALUES('x','jobspy','indeed','India',700,NULL,'indeed')"
    )
    reg.commit()
    data = snapshot.build(now=1000)
    assert data["oldest_due"][("indeed", "listing")] == 300
    assert data["legacy"]["oldest_due"]["jobspy"] == 300


def test_snapshot_replacement_removes_vanished_label_children(reg):
    one = snapshot.build(now=1000)
    one["legacy"]["boards"][("audit_test", "vendor", "fast")] = 1
    metrics._publish_registry_snapshot(one, 0.01)
    assert REGISTRY.get_sample_value(
        "feed_registry_boards", {"kind": "audit_test", "ats": "vendor",
                                 "poll_tier": "fast"}) == 1

    two = snapshot.build(now=1001)
    two["legacy"]["boards"][("audit_test", "vendor", "floor")] = 1
    metrics._publish_registry_snapshot(two, 0.01)
    assert REGISTRY.get_sample_value(
        "feed_registry_boards", {"kind": "audit_test", "ats": "vendor",
                                 "poll_tier": "fast"}) is None
    assert REGISTRY.get_sample_value(
        "feed_registry_boards", {"kind": "audit_test", "ats": "vendor",
                                 "poll_tier": "floor"}) == 1


def test_failed_build_keeps_previous_complete_snapshot(reg, monkeypatch):
    assert metrics.refresh_registry_gauges()
    before = REGISTRY.get_sample_value("feed_registry_snapshot_completed_timestamp_seconds")
    monkeypatch.setattr("src.registry.snapshot.build",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert metrics.refresh_registry_gauges() is False
    assert REGISTRY.get_sample_value(
        "feed_registry_snapshot_completed_timestamp_seconds") == before


def test_disabled_provider_is_explicit(reg, monkeypatch):
    monkeypatch.setattr(Config, "WELLFOUND_ENABLED", False)
    monkeypatch.setattr(Config, "WELLFOUND_FETCH_ONLY", False)
    data = snapshot.build(now=1000)
    assert data["enabled"][("wellfound", "scan_broad")] == 0
    assert data["enabled"][("wellfound", "scan_role")] == 0


def test_wellfound_scan_work_is_split_by_broad_and_role_roots(reg):
    from src.registry import listings, scans
    listings.seed_targets([
        {"source": "wellfound", "provider": "wellfound", "kind": "broad",
         "slug": "india", "poll_tier": "fast", "floor_tier": "fast"},
        {"source": "wellfound", "provider": "wellfound", "kind": "role",
         "slug": "backend", "poll_tier": "fast", "floor_tier": "fast"},
    ], now=700)
    reg.execute("UPDATE listing_targets SET next_poll_at=700 WHERE provider='wellfound'")
    reg.commit()
    assert scans.start_due_generations("wellfound", 4, now=1000) == 2
    data = snapshot.build(now=1000)
    assert data["queue"][("wellfound", "scan_broad", "runnable")] == 1
    assert data["queue"][("wellfound", "scan_role", "runnable")] == 1
    assert data["queue"][("wellfound", "generation_broad", "active")] == 1
    assert data["queue"][("wellfound", "generation_role", "active")] == 1


def test_wellfound_catalog_age_and_attempt_outcome_are_independently_visible(reg):
    from src.registry import source_catalogs
    source_catalogs.adopt("wellfound_roles", [f"role-{i}" for i in range(400)],
                          minimum=400, version="v1", now=500)
    source_catalogs.note_attempt("wellfound_roles", outcome="rejected",
                                 reason="schema_failed", now=900)
    data = snapshot.build(now=1000)
    metrics._publish_registry_snapshot(data, 0.01)
    assert REGISTRY.get_sample_value("feed_wellfound_catalog_age_seconds") == 500
    assert REGISTRY.get_sample_value(
        "feed_wellfound_catalog_last_attempt_timestamp_seconds") == 900
    assert REGISTRY.get_sample_value(
        "feed_wellfound_catalog_refresh_state",
        {"outcome": "rejected", "reason": "schema_failed"}) == 1


def test_large_board_page_and_generation_debt_are_visible(reg):
    from src.registry import board_scans
    reg.execute(
        "INSERT INTO ats_boards(id,ats,slug,next_poll_at,source) "
        "VALUES('sr:large','sr','large',700,'test')")
    reg.commit()
    board = dict(reg.execute(
        "SELECT * FROM ats_boards WHERE id='sr:large'").fetchone())
    board_scans.start("ats", board, provider="smartrecruiters", now=1000)
    data = snapshot.build(now=1000)
    assert data["queue"][("smartrecruiters", "listing_page", "runnable")] == 1
    assert data["queue"][("smartrecruiters", "board_generation", "active")] == 1
    assert data["enabled"][("smartrecruiters", "listing_page")] == 1


def test_enabled_flags_are_independent_across_provider_families(reg, monkeypatch):
    monkeypatch.setattr(Config, "ATS_INGESTER_ENABLED", False)
    monkeypatch.setattr(Config, "WORKDAY_ENABLED", False)
    monkeypatch.setattr(Config, "JOBSPY_ENABLED", True)
    monkeypatch.setattr(Config, "NICHE_ENABLED", False)
    data = snapshot.build(now=1000)
    assert data["enabled"][("greenhouse", "listing")] == 0
    assert data["enabled"][("workday", "listing")] == 0
    assert data["enabled"][("indeed", "listing")] == 1
    assert data["enabled"][("linkedin", "detail")] == 1
    assert data["enabled"][("internshala", "listing")] == 0


def test_finished_detail_rows_are_terminal_and_do_not_age_the_queue(reg):
    """Release soak: only four terminal names were hard-coded here, so rows finished as
    complete_with_experience / complete_checked_unstated / posting_gone counted as runnable
    and their old next_attempt_at drove the oldest-due age."""
    from src.registry import detail_work
    for index, state in enumerate(sorted(detail_work.TERMINAL)):
        key = detail_work.enqueue("linkedin", f"li:{index}", "fp", {"n": index}, now=100)
        detail_work.settle(key, state, now=150)
    open_key = detail_work.enqueue("linkedin", "li:open", "fp", {"n": "open"}, now=900)
    data = snapshot.build(now=1000)
    assert data["queue"][("linkedin", "detail", "terminal")] == len(detail_work.TERMINAL)
    assert data["queue"][("linkedin", "detail", "runnable")] == 1
    assert data["oldest_due"][("linkedin", "detail")] == 100
    assert open_key


def test_dead_scan_work_is_terminal_and_does_not_age_the_queue(reg):
    reg.execute(
        "INSERT INTO scan_generations(generation_id,root_target_id,provider,scheduled_at,"
        "deadline_at,state,created_at,updated_at) "
        "VALUES('g1','t1','indeed',100,2000,'active',100,100)")
    reg.execute(
        "INSERT INTO scan_work(work_id,generation_id,provider,page_index,continuation,state,"
        "next_attempt_at,created_at,updated_at) VALUES"
        "('w-dead','g1','indeed',0,'{}','dead',700,100,700),"
        "('w-open','g1','indeed',1,'{}','pending',900,900,900)")
    reg.commit()
    data = snapshot.build(now=1000)
    assert data["queue"][("indeed", "scan", "terminal")] == 1
    assert data["queue"][("indeed", "scan", "runnable")] == 1
    assert data["oldest_due"][("indeed", "scan")] == 100
