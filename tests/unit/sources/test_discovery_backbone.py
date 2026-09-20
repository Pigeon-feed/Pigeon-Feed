import pytest

from src.sources import discovery_backbone as db
from src.sources import jobspy, naukri
from src.sources.query_vocabulary import SITE_ROLE_PROBES


def test_broad_targets_are_delivery_disabled_and_not_seeded_in_production():
    for path in db.SUPPORTED_PATHS:
        assert db.broad_target(path)["delivery_disabled"] is True
    seeded = jobspy.seed_specs()
    assert not any(s.get("query_kind", "").startswith("broad") for s in seeded)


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


def test_unknown_path_is_rejected():
    with pytest.raises(ValueError):
        db.broad_target("mystery")
