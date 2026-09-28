import pytest

from src.sources import discovery_backbone as db
from src.sources import jobspy, naukri
from src.sources.query_vocabulary import SITE_ROLE_PROBES


def test_measurement_helpers_remain_delivery_disabled_but_native_backbones_are_seeded():
    for path in db.SUPPORTED_PATHS:
        assert db.broad_target(path)["delivery_disabled"] is True
    seeded = jobspy.seed_specs()
    assert any(s.get("query_kind") == "country_backbone" and s["kind"] == "indeed"
               for s in seeded)
    assert any(s.get("query_kind") == "geography_backbone" and s["kind"] == "linkedin"
               for s in seeded)
    assert any(s.get("query_kind") == "department_backbone" and s["kind"] == "naukri"
               for s in seeded)
    assert all(not s.get("delivery_enabled", True)
               for s in seeded if s.get("query_kind") == "residual_control")


def test_initial_jobspy_residuals_are_established_tech_not_nontech_probes():
    rows = db.residual_targets("linkedin")
    slugs = {r["slug"].split("|", 1)[0] for r in rows}
    assert "software engineer" in slugs
    assert not (slugs & set(SITE_ROLE_PROBES["linkedin"]))
    assert all(r["delivery_disabled"] for r in rows)


def test_naukri_broad_target_uses_every_published_department():
    target = db.broad_target("naukri")
    term = target["slug"].split("|", 1)[0]
    assert term == "dept:all"
    assert set(naukri._department_gids(term)) == set(naukri.ALL_DEPARTMENTS)
    assert set(naukri.DEPARTMENTS) < set(naukri.ALL_DEPARTMENTS)


def test_naukri_production_manifest_has_each_department_as_a_resumable_root():
    rows = [s for s in jobspy.seed_specs(sites=["naukri"])
            if s.get("query_kind") == "department_backbone"]
    assert {s["slug"].split("|", 1)[0] for s in rows} == {
        f"dept:{department_id}" for department_id in naukri.ALL_DEPARTMENTS
    }
    assert all(s["delivery_enabled"] and s["state"] == "backbone" for s in rows)


def test_unknown_path_is_rejected():
    with pytest.raises(ValueError):
        db.broad_target("mystery")
