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


def test_role_catalog_accepts_current_relative_and_absolute_paths_with_legacy_compatibility():
    current = "".join(
        f'<a href="/role/role-{index}">Role {index}</a>' for index in range(405)
    )
    text = current + """
        <a href="https://wellfound.com/role/software-engineer?ref=browse">Software</a>
        <a href="/role/l/backend-engineer/india">Backend legacy</a>
        <a href="https://evil.example/role/injected">Off host</a>
        <a href="/role/software-engineer/jobs">Too deep</a>
        <a href="?role=query-only">Query only</a>
        <a href="/role/l">Reserved</a>
    """
    roles, diagnostics = wellfound.parse_role_catalog(text)
    assert "software-engineer" in roles and "backend-engineer" in roles
    assert "injected" not in roles
    assert diagnostics == {"generic_path_count": 406, "legacy_path_count": 1,
                           "accepted_unique_count": 407}


def test_fetch_role_catalog_returns_bounded_schema_diagnostics(mocker):
    text = "".join(f'<a href="/role/role-{index}">x</a>' for index in range(401))
    response = type("R", (), {
        "status_code": 200, "text": text,
        "url": "https://wellfound.com/browse/tech-jobs",
        "headers": {"content-type": "text/html; charset=utf-8"},
    })()
    session = mocker.Mock()
    session.get.return_value = response
    roles, fingerprint, diagnostics = wellfound.fetch_role_catalog(session)
    assert len(roles) == 401 and len(fingerprint) == 64
    assert diagnostics["status"] == 200
    assert diagnostics["final_host"] == "wellfound.com"
    assert diagnostics["generic_path_count"] == 401
    assert diagnostics["legacy_path_count"] == 0
    assert diagnostics["accepted_unique_count"] == 401
    assert len(diagnostics["response_fingerprint"]) == 64


@pytest.mark.parametrize("text", [
    '<html><title>Log in</title><a href="/login">Login</a></html>',
    '<html><title>Challenge</title><a href="/role/software-engineer">one</a></html>',
])
def test_login_challenge_or_truncated_catalog_never_replaces_lkg(mocker, text):
    response = type("R", (), {"status_code": 200, "text": text,
                               "url": "https://wellfound.com/login", "headers": {}})()
    session = mocker.Mock()
    session.get.return_value = response
    with pytest.raises(wellfound.WellfoundError) as caught:
        wellfound.fetch_role_catalog(session)
    assert caught.value.kind == "schema_failed"
    assert caught.value.diagnostics["accepted_unique_count"] < 400


def test_seed_has_one_priority_backbone_and_official_residuals():
    specs = wellfound.seed_specs(["backend-engineer", "accountant"])
    assert specs[0]["kind"] == "broad" and specs[0]["poll_tier"] == "hot"
    assert {s["slug"] for s in specs[1:]} == {"backend-engineer", "accountant"}
    assert all(s["kind"] == "role" and s["poll_tier"] == "floor" for s in specs[1:])


# --------------------------------------------------------------- listing archive hook
def test_every_job_node_is_archived_even_when_the_feed_keeps_none(mocker, archive_spool):
    mocker.patch("src.sources.wellfound._get", return_value=_page(page_count=1))
    rows, _meta = wellfound.fetch_target(
        object(), {"kind": "broad", "slug": "india", "page": 1}, lambda hashes: set())
    assert rows == []
    stored = archive_spool.rows()
    assert len(stored) == 1 and stored[0]["source"] == "wellfound.com"
    assert stored[0]["board"] == "broad:india"
    item = stored[0]["item"]
    assert item["id"] == "123" and item["description"] == "Build payment APIs."
    assert item["minExperience"] == 2                         # the vendor's node, not our row
