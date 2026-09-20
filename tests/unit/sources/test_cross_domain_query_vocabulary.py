"""Cross-domain discovery is versioned, source-specific, and capacity-aware."""
from src.sources import jobspy, niche
from src.sources.coverage_catalogs import COVERAGE_CATALOG_VERSION
from src.sources.query_vocabulary import SITE_ROLE_PROBES


def test_jobspy_residual_controls_start_country_only_and_cannot_deliver():
    specs = jobspy.seed_specs()
    for site, terms in SITE_ROLE_PROBES.items():
        for term in terms:
            rows = [s for s in specs if s["kind"] == site
                    and s["slug"].startswith(term + "|")]
            assert len(rows) == 1
            assert rows[0]["slug"].endswith("|India")
            assert rows[0]["state"] == "shadow"
            assert rows[0]["query_kind"] == "residual_control"
            assert rows[0]["delivery_enabled"] is False
            assert rows[0]["vocabulary_version"] == COVERAGE_CATALOG_VERSION


def test_each_jobspy_site_has_real_cross_domain_probes():
    for site in jobspy.DEFAULT_SITES:
        terms = set(SITE_ROLE_PROBES[site])
        assert {"sales executive", "hr generalist", "accountant",
                "mechanical engineer", "nurse", "teacher"} <= terms


def test_niche_has_source_native_backbones_and_delivery_disabled_controls():
    specs = niche.seed_specs()
    assert {s["source"] for s in specs if s["state"] == "backbone"} == {
        "unstop", "cutshort", "internshala"}
    controls = [s for s in specs if s["state"] == "shadow"]
    assert controls and all(not s["delivery_enabled"] for s in controls)
    assert all(s["vocabulary_version"] == COVERAGE_CATALOG_VERSION for s in specs)


def test_query_targets_have_provisional_role_ids_but_matcher_never_consumes_them():
    specs = jobspy.seed_specs(sites=["indeed"])
    backbone = [s for s in specs if s["state"] == "backbone"]
    residuals = [s for s in specs if s["query_kind"] == "residual_control"]
    assert backbone and all(s.get("canonical_role_id") is None for s in backbone)
    assert residuals and all(s.get("canonical_role_id", "").startswith("query.")
                             for s in residuals)


def test_old_title_matrix_is_measurement_only_after_geography_backbone_cutover():
    specs = jobspy.seed_specs(sites=["linkedin"])
    for term in ("program manager", "quality engineer"):
        rows = [s for s in specs if s["slug"].startswith(term + "|")]
        assert len(rows) == 1 and rows[0]["slug"].endswith("|India")
        assert rows[0]["state"] == "shadow"
        assert rows[0]["delivery_enabled"] is False
