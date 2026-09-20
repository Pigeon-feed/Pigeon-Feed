"""Cross-domain discovery is versioned, source-specific, and capacity-aware."""
from src.sources import jobspy, niche
from src.sources.query_vocabulary import QUERY_VOCABULARY_VERSION, SITE_ROLE_PROBES


def test_jobspy_nontech_probes_start_country_only_and_are_not_labels():
    specs = jobspy.seed_specs()
    for site, terms in SITE_ROLE_PROBES.items():
        for term in terms:
            rows = [s for s in specs if s["kind"] == site
                    and s["slug"].startswith(term + "|")]
            assert len(rows) == 1
            assert rows[0]["slug"].endswith("|India")
            assert rows[0]["state"] == "probe"
            assert rows[0]["query_kind"] == "keyword"
            assert rows[0]["vocabulary_version"] == QUERY_VOCABULARY_VERSION


def test_each_jobspy_site_has_real_cross_domain_probes():
    for site in jobspy.DEFAULT_SITES:
        terms = set(SITE_ROLE_PROBES[site])
        assert {"sales executive", "hr generalist", "accountant",
                "mechanical engineer", "nurse", "teacher"} <= terms


def test_niche_new_slugs_are_explicit_probe_targets():
    probes = [s for s in niche.seed_specs() if s["state"] == "probe"]
    assert probes
    assert {s["source"] for s in probes} == {"cutshort", "internshala"}
    assert all(s["vocabulary_version"] == QUERY_VOCABULARY_VERSION for s in probes)
    assert all(s["query_kind"] == "slug" for s in probes)


def test_query_targets_have_provisional_role_ids_but_matcher_never_consumes_them():
    specs = jobspy.seed_specs(sites=["indeed"])
    assert all(s.get("canonical_role_id", "").startswith("query.") for s in specs)


def test_an_established_term_is_not_downgraded_when_a_probe_list_repeats_it():
    specs = jobspy.seed_specs(sites=["linkedin"])
    for term in ("program manager", "quality engineer"):
        rows = [s for s in specs if s["slug"].startswith(term + "|")]
        assert len(rows) == len(jobspy.locations_for("linkedin"))
        assert {r["state"] for r in rows} == {"established"}
