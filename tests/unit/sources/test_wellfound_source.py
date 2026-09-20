import json

import pytest

from src.sources import wellfound


def _page(*, page_count=2):
    state = {
        "ROOT_QUERY": {"talent({})": {"__ref": "Talent:1"}},
        "Talent:1": {"pageCount": page_count, "results": [{"__ref": "Startup:1"}]},
        "Startup:1": {"__typename": "StartupResult", "name": "Acme",
                      "highlightedJobListings": [{"__ref": "Job:1"}]},
        "Job:1": {"__typename": "JobListingSearchResult", "id": "123",
                  "slug": "backend-engineer", "title": "Backend Engineer",
                  "description": "Build payment APIs.",
                  "locationNames": ["Bengaluru"], "remote": True,
                  "remoteConfig": {"acceptedRemoteLocations": [{"name": "India"}]},
                  "liveStartAt": "2026-09-20T08:00:00Z",
                  "minExperience": 2, "maxExperience": 4},
        # The old parser walked the entire Apollo cache and would emit this unrelated object.
        "Job:orphan": {"__typename": "JobListingSearchResult", "id": "999",
                       "slug": "orphan", "title": "Orphan Job"},
    }
    payload = {"props": {"pageProps": {"apolloState": {"data": state}}}}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'


def test_parser_follows_only_the_resolved_talent_graph_and_preserves_source_truth():
    rows, pages = wellfound.parse_page(_page())
    assert pages == 2 and len(rows) == 1
    row = rows[0]
    assert row["id"] == "123" and row["company"] == "Acme"
    assert row["url"] == "https://wellfound.com/jobs/123-backend-engineer"
    assert row["job_type"] is None
    assert row["experience"] == "2-4 years"
    assert row["work_mode"] == "remote" and row["remote_scope"] == "india"
    assert row["role_evidence_raw"] == "Build payment APIs."


def test_fetch_target_is_one_resumable_page_and_uses_known_range_against_one_shrink(mocker):
    mocker.patch("src.sources.wellfound._get", return_value=_page(page_count=2))
    session = object()
    target = {"kind": "broad", "slug": "india", "page": 1,
              "_known_page_count": 4, "_scan_continuation": {"page": 1}}
    rows, meta = wellfound.fetch_target(session, target, lambda hashes: set(hashes))
    assert len(rows) == 1
    assert meta["reported_page_count"] == 2 and meta["effective_page_count"] == 4
    assert meta["next_continuation"]["page"] == 2
    assert meta["next_continuation"]["reported_page_count"] == 2


def test_missing_contract_is_a_schema_failure_not_a_healthy_empty():
    with pytest.raises(wellfound.WellfoundError) as caught:
        wellfound.parse_page("<html></html>")
    assert caught.value.kind == "schema_failed"


def test_role_catalog_requires_a_complete_native_taxonomy(mocker):
    session = mocker.Mock()
    session.get.return_value = type("R", (), {"status_code": 200, "text": (
        '<a href="/role/l/backend-engineer/india">Backend</a>')})()
    with pytest.raises(wellfound.WellfoundError) as caught:
        wellfound.fetch_role_catalog(session)
    assert caught.value.kind == "schema_failed"


def test_seed_has_one_priority_backbone_and_official_residuals():
    specs = wellfound.seed_specs(["backend-engineer", "accountant"])
    assert specs[0]["kind"] == "broad" and specs[0]["poll_tier"] == "hot"
    assert {s["slug"] for s in specs[1:]} == {"backend-engineer", "accountant"}
    assert all(s["kind"] == "role" and s["poll_tier"] == "floor" for s in specs[1:])
