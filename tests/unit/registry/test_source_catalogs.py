from src.config import Config
from src.registry import db as rdb
from src.registry import source_catalogs
import pytest


def _registry(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "REGISTRY_DB_PATH", str(tmp_path / "registry.db"), raising=False)
    rdb.reset()
    rdb.connect()


def test_catalog_adoption_is_complete_and_last_known_good(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    adopted = source_catalogs.adopt("roles", ["b", "a", "a"], minimum=2, version="v1", now=10)
    assert adopted["values"] == ["a", "b"]
    assert source_catalogs.load("roles") == adopted


def test_wellfound_page_range_grows_immediately_but_shrinks_only_after_two_complete_runs(
        tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    assert source_catalogs.note_wellfound_complete_page_count(100, now=1)["known"] == 100
    first = source_catalogs.note_wellfound_complete_page_count(98, now=2)
    assert first["known"] == 100 and first["shrink_confirmations"] == 1
    second = source_catalogs.note_wellfound_complete_page_count(98, now=3)
    assert second["known"] == 98 and source_catalogs.wellfound_page_count() == 98
    assert source_catalogs.note_wellfound_complete_page_count(101, now=4)["known"] == 101


def test_cutshort_refresh_is_complete_filters_residuals_and_is_last_known_good(
        tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    from src.registry import catalogs, listings
    from src.sources import niche

    residual_catalog = [
        f"{niche.CUTSHORT_CANONICAL_REPLACEMENTS.get(value, value)}-jobs"
        for value in list(niche.CUTSHORT_SKILLS) + list(niche.CUTSHORT_ROLE_PROBES)
    ]
    official = list(niche.CUTSHORT_BROAD_SLUGS) + residual_catalog + [
        f"official-{i}-jobs" for i in range(3000)
    ]
    monkeypatch.setattr(niche, "fetch_cutshort_catalog",
                        lambda: (official, "a" * 64))
    refreshed = catalogs.refresh_cutshort_catalog(now=10)

    version = refreshed["catalog"]["version"]
    assert "cutshort:" in version
    with rdb._lock:
        specs = [dict(row) for row in rdb.connect().execute(
            "SELECT * FROM listing_targets WHERE provider='cutshort' AND is_active=1"
        ).fetchall()]
    assert {row["slug"] for row in specs if row["query_kind"] == "broad_backbone"} == \
        set(niche.CUTSHORT_BROAD_SLUGS)
    assert "python" in {row["slug"] for row in specs
                        if row["query_kind"] == "residual_control"}
    accepted = source_catalogs.load("cutshort_categories")
    assert accepted["count"] == len(set(official))

    newer = official + ["another-official-role-jobs"]
    monkeypatch.setattr(niche, "fetch_cutshort_catalog",
                        lambda: (newer, "b" * 64))
    original_seed_specs = niche.seed_specs
    monkeypatch.setattr(niche, "seed_specs", lambda **_kwargs: [])
    with pytest.raises(ValueError, match="truncated catalog"):
        catalogs.refresh_cutshort_catalog(now=15)
    assert source_catalogs.load("cutshort_categories") == accepted
    monkeypatch.setattr(niche, "seed_specs", original_seed_specs)

    monkeypatch.setattr(niche, "fetch_cutshort_catalog",
                        lambda: (_ for _ in ()).throw(ConnectionError("blocked")))
    with pytest.raises(ConnectionError):
        catalogs.refresh_cutshort_catalog(now=20)
    results = catalogs.reconcile_code_catalogs(
        include_niche=True, include_jobspy=False, include_wellfound=False, now=20)
    assert results["cutshort"]["changed"] is False
    assert source_catalogs.load("cutshort_categories")["version"] == version


def test_wellfound_startup_uses_lkg_and_refresh_adopts_catalog_and_manifest_atomically(
        tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    from src.registry import catalogs
    from src.sources import wellfound

    monkeypatch.setattr(wellfound, "fetch_role_catalog",
                        lambda: (_ for _ in ()).throw(AssertionError("startup fetched network")))
    startup = catalogs.reconcile_code_catalogs(
        include_niche=False, include_jobspy=False, include_wellfound=True, now=1)
    assert startup["wellfound"]["total"] == 1

    roles = [f"role-{i}" for i in range(401)]
    monkeypatch.setattr(wellfound, "fetch_role_catalog", lambda: (roles, "c" * 64))
    refreshed = catalogs.refresh_wellfound_catalog(now=2)
    assert refreshed["manifest"]["total"] == 402
    accepted = source_catalogs.load("wellfound_roles")
    assert accepted["values"] == sorted(roles)
    assert source_catalogs.load_attempt("wellfound_roles")["outcome"] == "accepted"

    with rdb._lock:
        conn = rdb.connect()
        conn.execute("UPDATE registry_meta SET value='not-json' "
                     "WHERE key='source_catalog:wellfound_roles'")
        conn.commit()
    retained = catalogs.reconcile_code_catalogs(
        include_niche=False, include_jobspy=False, include_wellfound=True, now=2)
    assert retained["wellfound"]["status"] == "retained_lkg"
    with rdb._lock:
        active_count = rdb.connect().execute(
            "SELECT COUNT(*) FROM listing_targets WHERE provider='wellfound' AND is_active=1"
        ).fetchone()[0]
    assert active_count == 402
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("UPDATE registry_meta SET value=? WHERE key='source_catalog:wellfound_roles'",
                     (source_catalogs.encode(accepted),))
        conn.commit()

    newer = roles + ["role-new"]
    monkeypatch.setattr(wellfound, "fetch_role_catalog", lambda: (newer, "d" * 64))
    monkeypatch.setattr(wellfound, "seed_specs", lambda _roles: [])
    with pytest.raises(ValueError, match="truncated catalog"):
        catalogs.refresh_wellfound_catalog(now=3)
    assert source_catalogs.load("wellfound_roles") == accepted
    attempt = source_catalogs.load_attempt("wellfound_roles")
    assert attempt["outcome"] == "rejected" and attempt["attempted_at"] == 3


def test_wellfound_successful_refresh_adds_and_retires_only_role_residuals(
        tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    from src.registry import catalogs
    from src.sources import wellfound

    original = [f"role-{i}" for i in range(400)]
    replacement = original[1:] + ["role-new"]
    monkeypatch.setattr(wellfound, "fetch_role_catalog",
                        lambda: (original, "a" * 64, {"status": 200,
                                                       "generic_path_count": 400,
                                                       "accepted_unique_count": 400}))
    first = catalogs.refresh_wellfound_catalog(now=10)
    assert first["manifest"]["total"] == 401

    monkeypatch.setattr(wellfound, "fetch_role_catalog",
                        lambda: (replacement, "b" * 64, {"status": 200,
                                                          "generic_path_count": 400,
                                                          "accepted_unique_count": 400}))
    second = catalogs.refresh_wellfound_catalog(now=20)
    assert second["manifest"]["added"] == 1
    assert second["manifest"]["retired"] == 1
    with rdb._lock:
        conn = rdb.connect()
        active = {row[0] for row in conn.execute(
            "SELECT slug FROM listing_targets WHERE provider='wellfound' AND is_active=1"
        ).fetchall()}
    assert "india" in active and "role-new" in active and "role-0" not in active


def test_capacity_rejection_preserves_last_known_good_manifest(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch)
    from src.registry import catalogs

    old = [{"source": "jobspy", "kind": "linkedin", "slug": "control|India",
            "page": 1, "poll_tier": "floor", "floor_tier": "floor",
            "state": "shadow", "delivery_enabled": False}]
    catalogs.reconcile_provider_candidate("linkedin", old, "v1", now=1)
    oversized = [
        {"source": "jobspy", "kind": "linkedin", "slug": f"geo-{i}", "page": 1,
         "poll_tier": "hot", "floor_tier": "hot", "state": "backbone",
         "delivery_enabled": True}
        for i in range(200)
    ]
    with pytest.raises(ValueError, match="phone forecast"):
        catalogs.reconcile_provider_candidate("linkedin", oversized, "v2", now=2)
    with rdb._lock:
        conn = rdb.connect()
        catalog = conn.execute(
            "SELECT version,target_count FROM provider_catalogs WHERE provider='linkedin'"
        ).fetchone()
        active = conn.execute(
            "SELECT slug FROM listing_targets WHERE provider='linkedin' AND is_active=1"
        ).fetchall()
    assert tuple(catalog) == ("v1", 1)
    assert [row[0] for row in active] == ["control|India"]


def test_residual_controls_cannot_auto_promote_their_cadence():
    from src.registry.listing_tiers import apply_result
    from src.registry.outcomes import normalize_result

    target = {"id": "linkedin:control", "poll_tier": "floor", "floor_tier": "floor",
              "target_state": "shadow", "delivery_enabled": 0,
              "consecutive_failures": 0, "total_new": 0}
    update = apply_result(target, result=normalize_result(ok=True), rows_seen=10,
                          new_rows=10, now=100)
    assert update["poll_tier"] == "floor"
