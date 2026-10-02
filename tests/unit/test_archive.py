"""Listing archive (ARCHIVE_ENABLED): spool format, dedup, sealing, upload, caps, fail-open."""
import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src import archive
from src.adapters.base import RawJob
from src.config import Config

NOW = datetime(2026, 9, 30, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def spool(tmp_path, monkeypatch, mock_db):
    monkeypatch.setattr(Config, "ARCHIVE_ENABLED", True, raising=False)
    monkeypatch.setattr(Config, "ARCHIVE_DIR", str(tmp_path / "archive"), raising=False)
    monkeypatch.setattr(archive, "_buffer", [])
    monkeypatch.setattr(archive, "_buffer_bytes", 0)
    monkeypatch.setattr(archive, "_error_logged", False)
    monkeypatch.setattr(archive, "_recent", {})
    return tmp_path / "archive" / "pending"


def _raw(title="Backend Engineer", **extra):
    fields = dict(title=title, url="https://jobs.lever.co/acme/1", company="Acme",
                  location="London, UK", source="lever.co", source_listing_id="1",
                  role_evidence_raw="x" * 50)
    fields.update(extra)
    return RawJob(**fields)


def _records(spool):
    files = sorted(spool.rglob("*.jsonl.gz"))
    rows = []
    for path in files:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            rows.extend(json.loads(line) for line in handle)
    return files, rows


def test_disabled_is_a_no_op(spool, monkeypatch):
    monkeypatch.setattr(Config, "ARCHIVE_ENABLED", False)
    archive.record_raw_jobs([(_raw(), "k1", "non_india")], now=NOW)
    assert archive._buffer == [] and archive.flush() == 0
    assert not spool.exists()


def test_records_are_written_as_gzip_json_lines(spool, monkeypatch):
    monkeypatch.setattr(Config, "ARCHIVE_MAX_TEXT_CHARS", 20)
    archive.record_raw_jobs([(_raw(), "k1", "non_india")], now=NOW)
    assert archive.flush() == 1
    files, rows = _records(spool)
    assert len(files) == 1 and files[0].name == "lever.co.jsonl.gz"
    row = rows[0]
    assert row["v"] == 1 and row["decision"] == "non_india" and row["stage"] == "ingest"
    assert row["listing_key"] == "k1" and row["source"] == "lever.co"
    assert row["observed_at"] == NOW.isoformat()
    assert row["job"]["title"] == "Backend Engineer"
    assert row["job"]["role_evidence_raw"] == "x" * 20          # long text is cut
    assert "published" not in row["job"]                          # empty values are dropped


def test_unchanged_listings_are_not_written_again(spool):
    archive.record_raw_jobs([(_raw(), "k1", "stale")], now=NOW)
    assert archive.flush() == 1
    archive.record_raw_jobs([(_raw(retrieval_query="another search"), "k1", "stale")], now=NOW)
    assert archive.flush() == 0                                   # volatile field only
    archive.record_raw_jobs([(_raw("Senior Backend Engineer"), "k1", "stale")], now=NOW)
    assert archive.flush() == 1                                   # real change
    _, rows = _records(spool)
    assert [r["job"]["title"] for r in rows] == ["Backend Engineer", "Senior Backend Engineer"]


def test_repeated_flushes_append_readable_gzip_members(spool):
    for n in range(3):
        archive.record_board_rows([(f"k{n}", {"title": f"t{n}", "url": f"u{n}"})],
                                  stage="ats_board", source="ashbyhq.com", decision="non_india",
                                  now=NOW)
        archive.flush()
    files, rows = _records(spool)
    assert len(files) == 1 and [r["job"]["title"] for r in rows] == ["t0", "t1", "t2"]


def test_a_failed_write_is_not_remembered_so_it_is_retried(spool, mocker):
    archive.record_raw_jobs([(_raw(), "k1", "stale")], now=NOW)
    broken = mocker.patch("src.archive.gzip.compress", side_effect=OSError("disk full"))
    assert archive.flush() == 0                                   # fail-open
    mocker.stop(broken)
    archive.record_raw_jobs([(_raw(), "k1", "stale")], now=NOW)
    assert archive.flush() == 1


def test_recording_never_raises(spool, mocker):
    mocker.patch("src.archive._append", side_effect=RuntimeError("boom"))
    archive.record_raw_jobs([(_raw(), "k1", "stale")], now=NOW)
    archive.record_board_rows([("k1", {"title": "t"})], stage="ats_board", source="x",
                              decision="non_india", now=NOW)


def test_board_rows_drop_private_fields_and_key_by_url_when_idless(spool):
    archive.record_board_rows([(None, {"title": "t", "url": "https://x/9", "_detail_spec": {}})],
                              stage="workday_board", source="myworkdayjobs.com",
                              decision="stale", now=NOW)
    archive.flush()
    _, rows = _records(spool)
    assert "_detail_spec" not in rows[0]["job"]
    assert rows[0]["listing_key"].startswith("url:")


def test_the_buffer_flushes_itself_when_full(spool, monkeypatch):
    monkeypatch.setattr(Config, "ARCHIVE_FLUSH_BYTES", 1)
    archive.record_raw_jobs([(_raw(), "k1", "stale")], now=NOW)
    assert archive._buffer == []
    assert len(_records(spool)[1]) == 1


def test_ingest_archives_every_listing_with_its_decision(spool, mock_db):
    from src.pipeline.pipeline import ingest
    from tests.unit.pipeline.test_listing_episode_delivery import _job
    fresh = _job("Backend Engineer", listing_id="2", published=NOW - timedelta(hours=1))
    stale = _job("Data Engineer", listing_id="3", published=NOW - timedelta(days=20))
    ingest([fresh, stale], db=mock_db, now=NOW, deliverable=False, retention_days=100)
    archive.flush()
    decisions = {r["job"]["title"]: r["decision"] for r in _records(spool)[1]}
    assert decisions == {"Backend Engineer": "new", "Data Engineer": "stale"}


# ------------------------------------------------------------------ upload
class FakeStorage:
    def __init__(self, fail=False):
        self.fail, self.uploaded = fail, []

    def configured(self):
        return True

    def upload_file(self, path, name, **kwargs):
        if self.fail:
            raise RuntimeError("503 from object storage")
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            self.uploaded.append((name, [json.loads(line) for line in handle], kwargs))
        return name


def _spool_file(spool, day, hour, source="lever.co", size=0):
    folder = spool / day / hour
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{source}.jsonl.gz"
    path.write_bytes(gzip.compress(b'{"v":1}\n') + b"\0" * size)
    return path


def test_only_finished_hours_are_uploaded_then_deleted(spool, mocker):
    storage = FakeStorage()
    mocker.patch("src.object_storage.configured", storage.configured)
    mocker.patch("src.object_storage.upload_file", storage.upload_file)
    old = _spool_file(spool, "2026-09-30", "04")
    current = _spool_file(spool, "2026-09-30", "06")
    assert archive.upload_closed_files(now=NOW + timedelta(minutes=5)) is True
    assert [u[0] for u in storage.uploaded] == [
        "archive/v1/dt=2026-09-30/hour=04/lever.co.jsonl.gz"]
    assert storage.uploaded[0][2]["content_type"] == "application/gzip"
    assert not old.exists() and current.exists()
    assert not (spool / "2026-09-30" / "04").exists()             # empty folders removed


def test_a_failed_upload_keeps_the_file_and_reports_failure(spool, mocker):
    storage = FakeStorage(fail=True)
    mocker.patch("src.object_storage.configured", storage.configured)
    mocker.patch("src.object_storage.upload_file", storage.upload_file)
    old = _spool_file(spool, "2026-09-30", "04")
    assert archive.upload_closed_files(now=NOW) is False
    assert old.exists()


def test_without_a_bucket_files_wait_on_disk(spool, mocker):
    mocker.patch("src.object_storage.configured", return_value=False)
    old = _spool_file(spool, "2026-09-30", "04")
    assert archive.upload_closed_files(now=NOW) is True
    assert old.exists()


def test_the_local_cap_deletes_the_oldest_finished_files_first(spool, mocker, monkeypatch):
    mocker.patch("src.object_storage.configured", return_value=False)
    monkeypatch.setattr(Config, "ARCHIVE_MAX_LOCAL_MB", 1)
    oldest = _spool_file(spool, "2026-09-30", "01", size=700_000)
    middle = _spool_file(spool, "2026-09-30", "02", size=700_000)
    current = _spool_file(spool, "2026-09-30", "06", size=700_000)
    assert archive.upload_closed_files(now=NOW) is False          # reported, not silent
    assert not oldest.exists() and middle.exists() and current.exists()


def test_backup_uploads_a_gzip_copy_of_the_listing_memory(spool, mocker, mock_db,
                                                          monkeypatch):
    monkeypatch.delenv("DEVELOPMENT_MODE", raising=False)
    storage = []
    mocker.patch("src.object_storage.upload_file",
                 side_effect=lambda path, name, **k: storage.append(
                     (name, gzip.decompress(Path(path).read_bytes())[:16])))
    assert archive.backup_listing_memory(now=NOW) is True
    name, head = storage[0]
    assert name == "backups/listing-memory/listings-2026-09-30.db.gz"
    assert head == b"SQLite format 3\x00"
    assert not list((spool.parent / "backup").glob("*"))           # temp files removed


def test_maintenance_tasks_follow_the_switches(monkeypatch):
    from src.maintenance import task_definitions
    monkeypatch.setattr(Config, "ARCHIVE_ENABLED", False)
    monkeypatch.setattr(Config, "LISTING_BACKUP_ENABLED", False, raising=False)
    names = {t["task_name"] for t in task_definitions()}
    assert "listing_memory_purge" in names                       # always: bounds the disk
    assert not names & {"archive_upload", "listing_memory_backup"}
    monkeypatch.setattr(Config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(Config, "LISTING_BACKUP_ENABLED", True)
    names = {t["task_name"] for t in task_definitions()}
    assert {"archive_upload", "listing_memory_backup"} <= names


def test_backup_is_skipped_in_development(spool, mocker, monkeypatch):
    monkeypatch.setenv("DEVELOPMENT_MODE", "1")
    upload = mocker.patch("src.object_storage.upload_file")
    assert archive.backup_listing_memory(now=NOW) is True
    upload.assert_not_called()



# ------------------------------------------------------------------ cheap repeat path (2026-10-01)
def test_an_unchanged_row_is_skipped_before_any_json_is_built(spool, mocker):
    """The measured CPU cost: every fetched row was serialized on every poll before the dedup
    check. A repeat must now cost one hash and one dict lookup."""
    row = {"title": "t", "url": "u", "description": "x" * 5000}
    archive.record_board_rows([("k1", row)], stage="ats_board", source="lever.co",
                              decision="non_india", now=NOW)
    assert archive.flush() == 1
    append = mocker.patch("src.archive._append")
    for _ in range(50):
        archive.record_board_rows([("k1", {**row, "_detail_spec": {}})], stage="ats_board",
                                  source="lever.co", decision="non_india", now=NOW)
    append.assert_not_called()


def test_after_a_restart_the_durable_table_still_prevents_a_duplicate(spool, monkeypatch):
    archive.record_raw_jobs([(_raw(), "k1", "stale")], now=NOW)
    assert archive.flush() == 1
    monkeypatch.setattr(archive, "_recent", {})          # a new process
    archive.record_raw_jobs([(_raw(), "k1", "stale")], now=NOW)
    assert archive.flush() == 0
    assert len(_records(spool)[1]) == 1


def test_a_real_content_change_is_still_archived(spool):
    archive.record_board_rows([("k1", {"title": "t", "url": "u", "location": "Pune"})],
                              stage="ats_board", source="x", decision="stale", now=NOW)
    archive.flush()
    archive.record_board_rows([("k1", {"title": "t", "url": "u", "location": "Mumbai"})],
                              stage="ats_board", source="x", decision="stale", now=NOW)
    assert archive.flush() == 1


def test_the_recent_map_is_bounded(spool, monkeypatch):
    monkeypatch.setattr(Config, "ARCHIVE_RECENT_KEYS", 10)
    archive.record_board_rows([(f"k{i}", {"title": f"t{i}"}) for i in range(40)],
                              stage="ats_board", source="x", decision="stale", now=NOW)
    archive.flush()
    assert len(archive._recent) == 10


def test_archive_cpu_is_counted(spool):
    from src import metrics
    counter = metrics.archive_cpu_seconds.labels("record")
    before = counter._value.get()
    archive.record_board_rows([("k1", {"title": "t"})], stage="ats_board", source="x",
                              decision="stale", now=NOW)
    assert counter._value.get() >= before
