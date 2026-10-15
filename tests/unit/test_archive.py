"""Listing archive (ARCHIVE_ENABLED): the one hash rule, the spool, file windows, upload, caps,
fail-open.

The per-source hooks (that every fetched row reaches the archive BEFORE any filter) are tested
next to each source, in tests/unit/sources/ and tests/unit/discovery/.
"""
import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src import archive
from src.config import Config

NOW = datetime(2026, 9, 30, 6, 0, tzinfo=timezone.utc)
JOB = {"id": "1", "url": "https://jobs.lever.co/acme/1", "text": "Backend Engineer",
       "categories": {"location": "London, UK"}, "descriptionPlain": "Build payment APIs."}
FIELDS = {"title": "Backend Engineer", "location": "London, UK",
          "description": "Build payment APIs."}


@pytest.fixture
def spool(archive_spool):
    return archive_spool


def _record(rows, source="lever.co", **kwargs):
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("company", "Acme")
    archive.record(source, rows, **kwargs)


# ------------------------------------------------------------------ the record
def test_disabled_is_a_no_op(spool, monkeypatch):
    monkeypatch.setattr(Config, "ARCHIVE_ENABLED", False)
    _record([(JOB, FIELDS)])
    with archive.batch("lever.co") as rows:
        rows.add(JOB, **FIELDS)
    assert not spool.root.exists()


def test_a_row_is_stored_exactly_as_the_source_sent_it(spool):
    item = {**JOB, "descriptionPlain": "x" * 50_000, "_private": {"a": 1}, "empty": None}
    _record([(item, {**FIELDS, "description": item["descriptionPlain"]})], board="lv:acme")
    files, rows = spool.files(), spool.rows()
    assert len(files) == 1 and files[0].name == "lever.co.jsonl.gz"
    row = rows[0]
    assert row["v"] == 2 and row["kind"] == "list"
    assert row["source"] == "lever.co" and row["board"] == "lv:acme"
    assert row["fetched_at"] == NOW.isoformat()
    assert len(bytes.fromhex(row["hash"])) == 16
    assert row["item"] == item              # nothing cut, nothing dropped, no verdict added


# ------------------------------------------------------------------ the one rule
def test_the_same_content_is_stored_once(spool):
    _record([(JOB, FIELDS)])
    _record([(JOB, FIELDS)], now=NOW + timedelta(hours=3))
    assert len(spool.rows()) == 1


def test_ids_and_urls_are_not_part_of_the_hash(spool):
    """An aggregator re-lists the same job under a new id. That is the same content."""
    _record([(JOB, FIELDS)])
    _record([({**JOB, "id": "999", "url": "https://jobs.lever.co/acme/999"}, FIELDS)])
    assert len(spool.rows()) == 1


@pytest.mark.parametrize("field,value", [
    ("title", "Senior Backend Engineer"), ("location", "Pune, India"),
    ("experience", "3-5 years"), ("description", "Build lending APIs."),
    ("company", "Globex")])
def test_any_change_in_a_hashed_field_is_a_new_row(spool, field, value):
    _record([(JOB, FIELDS)])
    _record([(JOB, {**FIELDS, field: value})])
    assert len(spool.rows()) == 2


def test_whitespace_noise_is_not_a_new_row(spool):
    _record([(JOB, FIELDS)])
    _record([(JOB, {**FIELDS, "title": "  Backend   Engineer ",
                    "description": "Build\n\tpayment   APIs.\n"})])
    assert len(spool.rows()) == 1


def test_the_same_text_on_two_platforms_is_kept_twice(spool):
    _record([(JOB, FIELDS)], source="linkedin.com")
    _record([(JOB, FIELDS)], source="naukri.com")
    assert sorted(row["source"] for row in spool.rows()) == ["linkedin.com", "naukri.com"]
    assert sorted(path.name for path in spool.files()) == [
        "linkedin.com.jsonl.gz", "naukri.com.jsonl.gz"]


def test_a_list_row_and_its_detail_page_are_both_stored(spool):
    """A list row has no description. The detail page adds one, so it is new content."""
    card = {"title": "Backend Engineer", "location": "London, UK"}
    _record([(JOB, card)])
    _record([(JOB, card)])                                    # the list row again: skipped
    _record([({**JOB, "full": True}, FIELDS)], kind="detail")
    assert [row["kind"] for row in spool.rows()] == ["list", "detail"]


def test_content_is_stored_again_after_the_dedup_window(spool):
    _record([(JOB, FIELDS)])
    _record([(JOB, FIELDS)], now=NOW + timedelta(days=Config.ARCHIVE_DEDUP_DAYS - 1))
    assert len(spool.rows()) == 1
    _record([(JOB, FIELDS)], now=NOW + timedelta(days=Config.ARCHIVE_DEDUP_DAYS + 1))
    assert len(spool.rows()) == 2


def test_the_same_content_twice_in_one_page_is_stored_once(spool):
    _record([(JOB, FIELDS), ({**JOB, "id": "2"}, FIELDS), ({**JOB, "id": "3"}, FIELDS)])
    assert [row["item"]["id"] for row in spool.rows()] == ["1"]


# ------------------------------------------------------------------ rows with too little content
def test_title_only_rows_are_told_apart_by_their_fallback(spool):
    """"Software Engineer" from many companies must not collapse into one row."""
    rows = [({"title": "Software Engineer", "url": f"https://x/{n}"},
             {"title": "Software Engineer", "fallback": f"https://x/{n}"}) for n in range(3)]
    _record(rows, source="rss", company=None)
    _record(rows, source="rss", company=None)
    assert len(spool.rows()) == 3


def test_a_row_with_nothing_to_hash_is_kept_by_its_whole_item(spool):
    _record([({"junk": 1}, {}), ({"junk": 2}, {}), ({"junk": 1}, {}), ({}, {"title": ""})],
            company=None)
    assert [row["item"] for row in spool.rows()] == [{"junk": 1}, {"junk": 2}, {}]


def test_a_title_with_a_company_is_enough_content(spool):
    """A LinkedIn card: company + title + location, no description. Same card -> one row."""
    card = {"title": "Backend Engineer", "company": "Acme", "location": "Pune"}
    _record([({"id": "1"}, card)], source="linkedin.com", company=None)
    _record([({"id": "2"}, card)], source="linkedin.com", company=None)
    assert [row["item"] for row in spool.rows()] == [{"id": "1"}]


# ------------------------------------------------------------------ cost
def test_a_costly_item_is_built_only_when_the_row_is_stored(spool):
    """An HTML source passes the item as a function; a known card must not be parsed again."""
    built = []

    def item():
        built.append(1)
        return {"title": "Intern", "url": "https://internshala.com/job/detail/x-1"}

    for _ in range(5):
        _record([(item, {"fallback": "https://internshala.com/job/detail/x-1"})],
                source="internshala.com", company=None)
    assert len(built) == 1 and spool.items() == [item()]


def test_a_long_stream_is_checked_and_written_in_small_batches(spool):
    """Ashby sends a board as one stream; rows must not pile up in memory until it ends."""
    rows = archive.batch("ashbyhq.com", board="as:acme", company="Acme", now=NOW)
    for n in range(120):
        rows.add({"id": n}, title=f"Engineer {n}")
    assert len(spool.rows()) == 100 and len(rows.entries) == 20
    rows.close()
    assert len(spool.rows()) == 120


def test_an_unchanged_page_writes_nothing_and_serializes_nothing(spool, mocker):
    page = [({"id": n, "body": "x" * 5000}, {"title": f"Engineer {n}", "description": "x" * 5000})
            for n in range(40)]
    _record(page)
    dumps = mocker.spy(archive, "_dumps")
    write = mocker.spy(archive, "_write")
    for _ in range(10):
        _record(page)
    assert dumps.call_count == 0 and write.call_count == 0


def test_archive_cpu_is_counted(spool):
    from src import metrics
    counter = metrics.archive_cpu_seconds.labels("record")
    before = counter._value.get()
    _record([(JOB, FIELDS)])
    assert counter._value.get() >= before


# ------------------------------------------------------------------ nothing is lost, nothing breaks
def test_rows_fetched_before_an_error_are_still_stored(spool):
    with pytest.raises(RuntimeError):
        with archive.batch("lever.co", company="Acme", now=NOW) as rows:
            rows.add(JOB, **FIELDS)
            raise RuntimeError("the fetch failed after the first row")
    assert len(spool.rows()) == 1


def test_when_the_hash_table_cannot_be_read_rows_are_written_anyway(spool, mocker, mock_db):
    """A duplicate is better than a lost row."""
    mocker.patch.object(mock_db.listings, "archive_unseen", side_effect=RuntimeError("locked"))
    _record([(JOB, FIELDS)])
    _record([(JOB, FIELDS)])
    assert len(spool.rows()) == 2


def test_a_failed_write_waits_in_memory_and_is_written_by_the_next_call(spool, mocker):
    broken = mocker.patch("src.archive.gzip.compress", side_effect=OSError("disk full"))
    _record([(JOB, FIELDS)])                                   # fail-open, no exception
    assert spool.rows() == [] and len(archive._retry) == 1
    mocker.stop(broken)
    other = {**JOB, "id": "2"}
    _record([(other, {**FIELDS, "title": "Data Engineer"})])
    assert [row["item"]["id"] for row in spool.rows()] == ["1", "2"]
    assert archive._retry == [] and archive._retry_bytes == 0
    _record([(JOB, FIELDS)])                                   # now remembered: not again
    assert len(spool.rows()) == 2


def test_the_upload_task_also_drains_the_retry_buffer(spool, mocker):
    broken = mocker.patch("src.archive.gzip.compress", side_effect=OSError("disk full"))
    _record([(JOB, FIELDS)])
    mocker.stop(broken)
    mocker.patch("src.object_storage.configured", return_value=False)
    archive.upload_closed_files(now=NOW)
    assert len(spool.rows()) == 1 and archive._retry == []


def test_the_retry_buffer_is_bounded(spool, mocker, monkeypatch):
    """A disk that stays full must not turn into a memory problem on a 1 GB server."""
    monkeypatch.setattr(Config, "ARCHIVE_RETRY_MAX_MB", 0.01, raising=False)       # ~10 KB
    mocker.patch("src.archive.gzip.compress", side_effect=OSError("disk full"))
    for n in range(10):
        _record([({"id": n, "body": "x" * 4000}, {"title": f"Engineer {n}"})])
    assert 1 <= len(archive._retry) <= 3
    assert archive._retry_bytes <= 3 * 4200
    assert archive._retry[-1][1][0].count(b'"id":9') == 1      # the newest rows are kept


def test_recording_never_raises(spool, mocker):
    mocker.patch("src.archive._write", side_effect=RuntimeError("boom"))
    mocker.patch("src.archive.content_hash", side_effect=RuntimeError("boom"))
    _record([(JOB, FIELDS)])
    _record(iter([(JOB, FIELDS), None]))                       # a broken row source
    mocker.patch("src.archive._store", side_effect=RuntimeError("boom"))
    _record([(JOB, {})])


def test_a_row_whose_fields_cannot_be_read_is_still_stored_and_costs_no_other_row(spool):
    """A source reads the hashed fields off the vendor's item. One odd item (a string where an
    object was expected) must not lose itself, and must not lose the rows after it."""
    vendor = [{"id": 1, "title": "Engineer", "location": {"name": "Pune"}},
              {"id": 2, "title": "Analyst", "location": "a string, not an object"},
              "not even an object", None,
              {"id": 3, "title": "Designer", "location": {"name": "Delhi"}}]
    archive.record("greenhouse.io", vendor, fields=lambda j: {
        "title": j.get("title"), "location": j["location"]["name"]}, company="Acme", now=NOW)
    assert spool.items() == [vendor[0], vendor[1], "not even an object", vendor[4]]
    archive.record("greenhouse.io", vendor, fields=lambda j: {
        "title": j.get("title"), "location": j["location"]["name"]}, company="Acme", now=NOW)
    assert len(spool.rows()) == 4                                # and they are deduplicated too


# ------------------------------------------------------------------ upload
class FakeStorage:
    def __init__(self, fail=False):
        self.fail, self.uploaded = fail, []

    def configured(self):
        return True

    def upload_file(self, path, name, **kwargs):
        if self.fail:
            raise RuntimeError("503 from object storage")
        self.uploaded.append((name, gzip.decompress(Path(path).read_bytes()), kwargs))
        return name


def _spool_file(spool, day, hour, source="lever.co", size=0):
    folder = spool.root / day / hour
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{source}.jsonl.gz"
    path.write_bytes(gzip.compress(b'{"v":2}\n') + b"\0" * size)
    return path


def _storage(mocker, fail=False):
    storage = FakeStorage(fail=fail)
    mocker.patch("src.object_storage.configured", storage.configured)
    mocker.patch("src.object_storage.upload_file", storage.upload_file)
    return storage


def test_only_finished_windows_are_uploaded_then_deleted(spool, mocker):
    """NOW is 06:00, inside the 00-08 window; the 16-24 window of the day before is finished."""
    storage = _storage(mocker)
    old = _spool_file(spool, "2026-09-29", "16")
    current = _spool_file(spool, "2026-09-30", "00")
    assert archive.upload_closed_files(now=NOW + timedelta(minutes=5)) is True
    assert [u[0] for u in storage.uploaded] == [
        "archive/v2/dt=2026-09-29/hour=16/lever.co.jsonl.gz"]
    assert storage.uploaded[0][2]["content_type"] == "application/gzip"
    assert storage.uploaded[0][2]["metadata"]["record-version"] == 2
    assert not old.exists() and current.exists()
    assert not (spool.root / "2026-09-29").exists()               # empty folders removed


def test_a_failed_upload_keeps_the_file_and_reports_failure(spool, mocker):
    _storage(mocker, fail=True)
    old = _spool_file(spool, "2026-09-29", "16")
    assert archive.upload_closed_files(now=NOW) is False
    assert old.exists()


def test_without_a_bucket_files_wait_on_disk(spool, mocker):
    mocker.patch("src.object_storage.configured", return_value=False)
    old = _spool_file(spool, "2026-09-29", "16")
    assert archive.upload_closed_files(now=NOW) is True
    assert old.exists()


def test_the_local_cap_deletes_the_oldest_finished_files_first(spool, mocker, monkeypatch):
    mocker.patch("src.object_storage.configured", return_value=False)
    monkeypatch.setattr(Config, "ARCHIVE_MAX_LOCAL_MB", 1)
    oldest = _spool_file(spool, "2026-09-29", "08", size=700_000)
    middle = _spool_file(spool, "2026-09-29", "16", size=700_000)
    current = _spool_file(spool, "2026-09-30", "00", size=700_000)
    assert archive.upload_closed_files(now=NOW) is False          # reported, not silent
    assert not oldest.exists() and middle.exists() and current.exists()


def test_admins_are_alerted_when_uploads_fail_for_hours(spool, mocker):
    """The spool is capped, so a long outage ends in deleted files. The admins must hear about
    it hours before that, once per ARCHIVE_UPLOAD_ALERT_HOURS, and not on a single failure."""
    alert = mocker.patch("src.notifier.admin_alerts.try_admin_alert")
    storage = _storage(mocker, fail=True)
    _spool_file(spool, "2026-09-29", "16")
    hours = Config.ARCHIVE_UPLOAD_ALERT_HOURS
    archive.upload_closed_files(now=NOW)
    archive.upload_closed_files(now=NOW + timedelta(hours=hours - 1))
    assert alert.call_count == 0
    archive.upload_closed_files(now=NOW + timedelta(hours=hours, minutes=1))
    archive.upload_closed_files(now=NOW + timedelta(hours=hours, minutes=6))
    assert alert.call_count == 1                                  # not every five minutes
    archive.upload_closed_files(now=NOW + timedelta(hours=2 * hours, minutes=10))
    assert alert.call_count == 2
    sent = mocker.Mock()
    alert.call_args.args[0](sent)                                 # the alert text itself
    title, details, _action = sent.send_api_critical_alert.call_args.args
    assert "archive" in title.lower() and "MB" in details
    storage.fail = False
    assert archive.upload_closed_files(now=NOW + timedelta(hours=3 * hours)) is True
    assert archive._upload_failing_since is None                  # recovered: the clock resets



# ------------------------------------------------------------------ file windows (three a day)
def _at(hour, minute=0):
    return datetime(2026, 9, 30, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize("clock,folder", [
    ((0, 0), "00"), ((7, 59), "00"), ((8, 0), "08"), ((15, 59), "08"), ((16, 0), "16"),
    ((23, 59), "16")])
def test_a_source_has_one_file_per_eight_hour_window(spool, monkeypatch, clock, folder):
    monkeypatch.setattr(archive, "_utcnow", lambda: _at(*clock))
    _record([(JOB, FIELDS)])
    assert [path.relative_to(spool.root).as_posix() for path in spool.files()] == [
        f"2026-09-30/{folder}/lever.co.jsonl.gz"]


def test_a_file_is_uploaded_only_after_its_window_has_ended(spool, mocker, monkeypatch):
    storage = _storage(mocker)
    clock = [_at(1)]
    monkeypatch.setattr(archive, "_utcnow", lambda: clock[0])
    _record([(JOB, FIELDS)])
    clock[0] = _at(7, 55)
    _record([({**JOB, "id": "2"}, {**FIELDS, "title": "Data Engineer"})])
    assert archive.upload_closed_files() is True and storage.uploaded == []
    clock[0] = _at(8, 1)
    _record([({**JOB, "id": "3"}, {**FIELDS, "title": "Designer"})])   # the next window's file
    assert archive.upload_closed_files() is True
    assert [upload[0] for upload in storage.uploaded] == [
        "archive/v2/dt=2026-09-30/hour=00/lever.co.jsonl.gz"]
    sent = [json.loads(line)["item"]["id"] for line in storage.uploaded[0][1].splitlines()]
    assert sent == ["1", "2"]                                    # the whole window in one file
    assert [row["item"]["id"] for row in spool.rows()] == ["3"]  # still open, still on disk


@pytest.mark.parametrize("hours,folders", [
    (12, ["00", "12"]), (24, ["00", "00"]), (1, ["07", "13"]),
    (5, ["00", "08"])])                       # 5 does not cut a day evenly: treated as 8
def test_the_window_length_is_a_config_value(monkeypatch, hours, folders):
    monkeypatch.setattr(Config, "ARCHIVE_FILE_HOURS", hours, raising=False)
    assert [archive._window(_at(7, 30))[1], archive._window(_at(13, 30))[1]] == folders


def test_files_left_by_archive_version_1_go_up_once_under_their_own_prefix(spool, mocker):
    """At the deploy the old hourly spool still holds files with version 1 records. They must
    not land under archive/v2, and the old folder must not stay on the disk for ever."""
    storage = _storage(mocker)
    old_root = spool.root.parent / "pending"
    folder = old_root / "2026-09-30" / "05"
    folder.mkdir(parents=True)
    (folder / "lever.co.jsonl.gz").write_bytes(gzip.compress(b'{"v":1}\n'))
    assert archive.upload_closed_files(now=NOW) is True
    assert [(upload[0], upload[2]["metadata"]["record-version"])
            for upload in storage.uploaded] == [
        ("archive/v1/dt=2026-09-30/hour=05/lever.co.jsonl.gz", 1)]
    assert not old_root.exists()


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
    assert not list((spool.root.parent / "backup").glob("*"))      # temp files removed


def test_maintenance_tasks_follow_the_switches(monkeypatch):
    from src.maintenance import task_definitions
    monkeypatch.setattr(Config, "ARCHIVE_ENABLED", False)
    monkeypatch.setattr(Config, "LISTING_BACKUP_ENABLED", False, raising=False)
    names = {t["task_name"] for t in task_definitions()}
    assert "listing_memory_purge" in names                       # always: bounds the disk
    assert "registry_work_purge" in names                        # always: bounds dispatcher history
    assert not names & {"archive_upload", "listing_memory_backup"}
    monkeypatch.setattr(Config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(Config, "LISTING_BACKUP_ENABLED", True)
    names = {t["task_name"] for t in task_definitions()}
    assert {"archive_upload", "listing_memory_backup"} <= names


def test_registry_maintenance_uses_the_approved_cadences():
    from src.maintenance import task_definitions
    tasks = {task["task_name"]: task for task in task_definitions()}
    assert (tasks["registry_snapshot"]["schedule_version"],
            tasks["registry_snapshot"]["interval_seconds"]) == ("v3", 300)
    assert (tasks["registry_work_purge"]["schedule_version"],
            tasks["registry_work_purge"]["interval_seconds"]) == ("v2", 6 * 3600)


def test_backup_is_skipped_in_development(spool, mocker, monkeypatch):
    monkeypatch.setenv("DEVELOPMENT_MODE", "1")
    upload = mocker.patch("src.object_storage.upload_file")
    assert archive.backup_listing_memory(now=NOW) is True
    upload.assert_not_called()

