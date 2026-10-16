import json
import sqlite3
import sys
from pathlib import Path

import pytest


TOOLS = Path(__file__).resolve().parents[3] / "tools"
sys.path.insert(0, str(TOOLS))

import board_inventory as bi  # noqa: E402


@pytest.fixture
def inventory(tmp_path):
    inv = bi.Inventory(tmp_path / "inventory.duckdb")
    yield inv
    inv.close()


def test_same_source_revision_and_checksum_is_resumable(inventory):
    rows = [bi.DiscoveryRecord("https://boards.greenhouse.io/Acme", "Greenhouse")]
    first = inventory.ingest(rows, method="latmay", source_uri="https://example/data.csv",
                             source_version="v1", input_sha256="abc")
    second = inventory.ingest(rows, method="latmay", source_uri="https://example/data.csv",
                              source_version="v1", input_sha256="abc")

    assert first["accepted_rows"] == 1 and first["skipped"] is False
    assert second["accepted_rows"] == 1 and second["skipped"] is True
    assert inventory.cx.execute("SELECT count(*) FROM boards").fetchone()[0] == 1
    assert inventory.cx.execute("SELECT occurrences FROM observations").fetchone()[0] == 1
    assert inventory.completed_source_revision(
        method="latmay", source_uri="https://example/data.csv", source_version="v1"
    )["run_id"] == first["run_id"]


def test_a_changed_dataset_revision_adds_evidence_without_duplicating_board(inventory):
    row = [bi.DiscoveryRecord("https://jobs.lever.co/acme", "Lever")]
    inventory.ingest(row, method="vendor", source_uri="x", source_version="one",
                     input_sha256="one", observed_at="2026-01-01T00:00:00+00:00")
    inventory.ingest(row, method="vendor", source_uri="x", source_version="two",
                     input_sha256="two", observed_at="2026-02-01T00:00:00+00:00")

    assert inventory.cx.execute("SELECT count(*) FROM boards").fetchone()[0] == 1
    observation = inventory.cx.execute(
        "SELECT source_version, occurrences, first_seen, last_seen FROM observations").fetchone()
    assert observation == ("two", 2, "2026-01-01T00:00:00+00:00",
                           "2026-02-01T00:00:00+00:00")


@pytest.mark.parametrize("raw,platform,board_id", [
    ("http://boards.greenhouse.io/acme/?utm_source=x#top", "Greenhouse", "gh:acme"),
    ("https://foo.breezy.hr/", "Breezy HR", "bz:foo"),
    ("https://recruit.hirebridge.com/v3/jobs/list.aspx?cid=7648&source=Indeed",
     "HireBridge", "hb:7648"),
    ("https://acme.taleo.net/careersection/external/jobsearch.ftl",
     "Taleo", "tl:acme/external"),
    ("https://acme.wd1.myworkdayjobs.com/External/job/1", "Workday", "wd:acme/External"),
    ("https://acme.wd1.myworkdayjobs.com/en-US/External/job/1", "Workday",
     "wd:acme/External"),
])
def test_supported_urls_get_production_catalog_identities(raw, platform, board_id):
    board = bi.canonicalize(bi.DiscoveryRecord(raw, platform))
    assert board.board_id == board_id
    assert board.production_supported is True


def test_workday_locale_only_landing_is_not_an_exact_catalog_identity():
    board = bi.canonicalize(bi.DiscoveryRecord(
        "https://acme.wd1.myworkdayjobs.com/en-US", "Workday"))
    assert board.catalog_key is None and board.candidate_ref is None


def test_unknown_platform_is_retained_as_a_candidate(inventory):
    result = inventory.ingest(
        [bi.DiscoveryRecord("https://jobs.example.test/careers", "New ATS")],
        method="new_method", source_uri="x", source_version="2026-10",
        input_sha256="new")
    board = inventory.cx.execute(
        "SELECT platform, platform_code, production_supported, validation_status FROM boards"
    ).fetchone()
    assert result["accepted_rows"] == 1
    assert board == ("new_ats", None, False, "unvalidated")


def test_bare_company_token_is_not_accepted_as_a_public_url():
    assert bi.normalize_url("cargill") is None


def test_csv_and_legacy_candidate_json_are_both_inputs():
    csv_rows = bi.read_records(
        b"canonical_url,ats_platform\nhttps://jobs.lever.co/acme,Lever\n", fmt="csv")
    json_rows = bi.read_records(b'{"gh":["acme"],"lv":["beta"]}', fmt="json")
    assert csv_rows[0].platform == "Lever"
    assert json_rows[0].url == "https://boards.greenhouse.io/acme"
    assert json_rows[1].url == "https://jobs.lever.co/beta"
    assert csv_rows[0].metadata == {}


def test_slug_only_csv_uses_each_rows_platform_template():
    rows = bi.read_records(
        b"ats_vendor,board_slug\ngreenhouse,acme\nashby,beta\n", fmt="csv",
        platform_column="ats_vendor", slug_column="board_slug")
    assert [row.url for row in rows] == [
        "https://boards.greenhouse.io/acme", "https://jobs.ashbyhq.com/beta"]


def test_slug_template_wins_over_a_provider_host_column():
    rows = bi.read_records(
        b"apply_host,ats_system,slug\njobs.ashbyhq.com,Ashby,Acme\n"
        b"careers.wipro.com,SAP SuccessFactors,wipro\n",
        fmt="csv", url_column="apply_host", platform_column="ats_system",
        slug_column="slug")
    assert rows[0].url == "https://jobs.ashbyhq.com/Acme"
    assert rows[1].url == "careers.wipro.com"


def test_remove_method_deletes_only_orphaned_boards(tmp_path):
    inv = bi.Inventory(tmp_path / "inventory.duckdb")
    shared = bi.DiscoveryRecord("https://jobs.lever.co/shared", "Lever")
    inv.ingest([shared, bi.DiscoveryRecord("https://jobs.lever.co/only-a", "Lever")],
               method="source_a", source_uri="a", source_version="v1", input_sha256="a")
    inv.ingest([shared], method="source_b", source_uri="b", source_version="v1",
               input_sha256="b")
    inv.close()
    args = type("Args", (), {"db": tmp_path / "inventory.duckdb",
                              "snapshot_dir": tmp_path / "snapshot", "method": "source_a",
                              "execute": True, "no_snapshot": True})
    bi._cmd_remove_method(args)
    check = bi.Inventory(args.db)
    assert check.cx.execute("SELECT board_id FROM boards").fetchall() == [("lv:shared",)]
    assert check.cx.execute("SELECT method FROM observations").fetchall() == [("source_b",)]
    check.close()


def test_unused_csv_fields_are_available_to_generic_import_filters():
    rows = bi.read_records(
        b"source_url,ats_system,verified\nhttps://jobs.example/careers,SAP SuccessFactors,true\n",
        fmt="csv", url_column="source_url", platform_column="ats_system")
    assert rows[0].metadata == {"verified": "true"}


def test_provider_map_json_supports_unsupported_platform_urls():
    data = json.dumps({"providers": {
        "recruitee": {"live": [["acme", 12]]},
        "teamtailor": {"live": [["beta", 3]]},
    }}).encode()
    rows = bi.read_records(data, fmt="json", json_provider_map=True)
    assert [row.url for row in rows] == [
        "https://acme.recruitee.com", "https://beta.teamtailor.com"]
    assert rows[0].metadata == {"source_value": 12}


def test_snapshot_is_deterministic_and_restores(tmp_path):
    db = tmp_path / "one.duckdb"
    inv = bi.Inventory(db)
    inv.ingest([bi.DiscoveryRecord("https://jobs.ashbyhq.com/acme", "Ashby")],
               method="sample", source_uri="x", source_version="v1", input_sha256="sum",
               observed_at="2026-10-05T00:00:00+00:00")
    out = tmp_path / "tracked"
    first = bi.snapshot(inv, out)
    first_bytes = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}
    second = bi.snapshot(inv, out)
    second_bytes = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}
    inv.close()

    assert first == second
    assert first_bytes == second_bytes
    restored = tmp_path / "restored.duckdb"
    bi.restore(out, restored)
    rebuilt = bi.Inventory(restored)
    assert rebuilt.cx.execute("SELECT board_id FROM boards").fetchone()[0] == "as:acme"
    rebuilt.close()


def test_prober_checkpoint_updates_only_matching_inventory_boards(tmp_path):
    inv = bi.Inventory(tmp_path / "inventory.duckdb")
    inv.ingest([bi.DiscoveryRecord("https://jobs.lever.co/acme", "Lever")],
               method="sample", source_uri="x", source_version="v1", input_sha256="sum")
    checkpoint = tmp_path / "prober.db"
    sq = sqlite3.connect(checkpoint)
    sq.execute("CREATE TABLE probed (platform TEXT, slug TEXT, ok INT, status INT, ts INT, "
               "PRIMARY KEY(platform, slug))")
    sq.executemany("INSERT INTO probed VALUES (?,?,?,?,?)", [
        ("lv", "acme", 1, 200, 1_780_000_000),
        ("lv", "missing", 0, 404, 1_780_000_000),
    ])
    sq.commit()
    sq.close()
    inv.close()

    args = type("Args", (), {"db": tmp_path / "inventory.duckdb",
                              "snapshot_dir": tmp_path / "snapshot",
                              "checkpoint": checkpoint, "validator": "ats_prober",
                              "no_snapshot": True})
    bi._cmd_import_prober(args)
    check = bi.Inventory(args.db)
    assert check.cx.execute(
        "SELECT validation_status FROM boards WHERE board_id='lv:acme'").fetchone()[0] == "live"
    assert check.cx.execute("SELECT count(*) FROM validations").fetchone()[0] == 1
    check.close()


def test_generic_validation_csv_resolves_board_url(tmp_path):
    inv = bi.Inventory(tmp_path / "inventory.duckdb")
    inv.ingest([bi.DiscoveryRecord("https://jobs.example.com/search/", "SuccessFactors")],
               method="sample", source_uri="x", source_version="v1", input_sha256="sum")
    inv.close()
    source = tmp_path / "validation.csv"
    source.write_text(
        "canonical_url,ats_platform,status,checked_at,india_jobs,variant\n"
        "https://jobs.example.com/search/,SuccessFactors,live,2026-10-05T00:00:00+00:00,12,unify\n",
        encoding="utf-8")
    args = type("Args", (), {"db": tmp_path / "inventory.duckdb",
                              "snapshot_dir": tmp_path / "snapshot", "input": source,
                              "validator": "sf_validator", "no_snapshot": True})
    bi._cmd_import_validations(args)
    check = bi.Inventory(args.db)
    assert check.cx.execute(
        "SELECT validation_status, india_jobs, variant FROM boards").fetchone() == (
            "live", 12, "unify")
    check.close()


def test_only_unvalidated_slug_boards_are_exported_to_the_prober(inventory):
    inventory.ingest([
        bi.DiscoveryRecord("https://boards.greenhouse.io/acme", "Greenhouse"),
        bi.DiscoveryRecord("https://jobs.example.test/", "Unknown ATS"),
    ], method="sample", source_uri="x", source_version="v1", input_sha256="sum")
    assert inventory.prober_candidates() == {"gh": ["acme"]}
    inventory.record_validation(board_id="gh:acme", validator="test", status="live")
    assert inventory.prober_candidates() == {}
    assert inventory.prober_candidates(include_validated=True) == {"gh": ["acme"]}


def test_bulk_validation_ignores_missing_and_preserves_newer_verdict(inventory):
    inventory.ingest([bi.DiscoveryRecord("https://jobs.lever.co/acme", "Lever")],
                     method="sample", source_uri="x", source_version="v1",
                     input_sha256="sum")
    matched, unmatched = inventory.record_validations([
        {"board_id": "lv:acme", "validator": "one", "status": "live",
         "checked_at": "2026-10-02T00:00:00+00:00"},
        {"board_id": "lv:missing", "validator": "one", "status": "rejected",
         "checked_at": "2026-10-02T00:00:00+00:00"},
    ])
    inventory.record_validations([
        {"board_id": "lv:acme", "validator": "older", "status": "rejected",
         "checked_at": "2026-10-01T00:00:00+00:00"},
    ])
    assert (matched, unmatched) == (1, 1)
    assert inventory.cx.execute(
        "SELECT validation_status FROM boards WHERE board_id='lv:acme'").fetchone()[0] == "live"


def test_summary_keeps_candidates_separate_from_measured_supply(inventory):
    inventory.ingest([
        bi.DiscoveryRecord("https://jobs.lever.co/a", "Lever"),
        bi.DiscoveryRecord("https://jobs.lever.co/b", "Lever"),
    ], method="sample", source_uri="x", source_version="v1", input_sha256="sum")
    inventory.record_validation(board_id="lv:a", validator="test", status="live",
                                total_jobs=20, india_jobs=4, fresh_india_jobs=2,
                                requests_per_visit=3)
    row = inventory.summary()[0]
    assert row["candidates"] == 2 and row["live"] == 1 and row["measured"] == 1
    assert row["jobs"] == 20 and row["india_jobs"] == 4 and row["fresh_india_jobs"] == 2


def test_source_summary_reports_marginal_candidate_yield(inventory):
    inventory.ingest([
        bi.DiscoveryRecord("https://jobs.lever.co/shared", "Lever"),
        bi.DiscoveryRecord("https://jobs.lever.co/only-a", "Lever"),
    ], method="source_a", source_uri="a", source_version="v1", input_sha256="a")
    inventory.ingest([
        bi.DiscoveryRecord("https://jobs.lever.co/shared", "Lever"),
        bi.DiscoveryRecord("https://jobs.lever.co/only-b", "Lever"),
    ], method="source_b", source_uri="b", source_version="v1", input_sha256="b")
    rows = {row["method"]: row for row in inventory.source_summary()}
    assert rows["source_a"]["candidates"] == 2
    assert rows["source_a"]["first_discoveries"] == 2
    assert rows["source_b"]["first_discoveries"] == 1
    assert rows["source_a"]["unique_candidates"] == 1
    assert rows["source_b"]["unique_candidates"] == 1


def test_source_overlap_can_filter_platform_and_live_boards(inventory):
    inventory.ingest([
        bi.DiscoveryRecord("https://jobs.lever.co/shared", "Lever"),
        bi.DiscoveryRecord("https://jobs.lever.co/only-a", "Lever"),
        bi.DiscoveryRecord("https://boards.greenhouse.io/shared", "Greenhouse"),
    ], method="source_a", source_uri="a", source_version="v1", input_sha256="a")
    inventory.ingest([
        bi.DiscoveryRecord("https://jobs.lever.co/shared", "Lever"),
        bi.DiscoveryRecord("https://jobs.lever.co/only-b", "Lever"),
        bi.DiscoveryRecord("https://boards.greenhouse.io/shared", "Greenhouse"),
    ], method="source_b", source_uri="b", source_version="v1", input_sha256="b")
    inventory.record_validation(board_id="lv:shared", validator="test", status="live")

    row = inventory.source_overlap(platform="lv")[0]
    assert row["candidates_a"] == 2 and row["candidates_b"] == 2
    assert row["intersection"] == 1 and row["union_size"] == 3
    assert row["smaller_source_covered_pct"] == 50.0
    live = inventory.source_overlap(platform="lever", live_only=True)[0]
    assert live["candidates_a"] == live["candidates_b"] == live["intersection"] == 1


def test_status_summary_can_filter_by_platform(inventory):
    inventory.ingest([
        bi.DiscoveryRecord("https://jobs.lever.co/a", "Lever"),
        bi.DiscoveryRecord("https://jobs.lever.co/b", "Lever"),
        bi.DiscoveryRecord("https://boards.greenhouse.io/c", "Greenhouse"),
    ], method="sample", source_uri="x", source_version="v1", input_sha256="sum")
    inventory.record_validation(board_id="lv:a", validator="test", status="live")
    assert inventory.status_summary(platform="lv") == [
        {"platform": "lever", "status": "live", "boards": 1},
        {"platform": "lever", "status": "unvalidated", "boards": 1},
    ]
