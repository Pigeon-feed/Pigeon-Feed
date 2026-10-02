"""Shared test fixtures + factories for the feed (jobs) test suite.

Auto-discovered by pytest (tests/conftest.py). Provides:
  - `_reset_db_singleton` (autouse): isolates the process-wide Database singleton per test
  - `mock_db`: an in-memory Database backed by mongomock (real query behaviour, no Mongo)
  - `make_job(**overrides)`: factory for a valid JobSchema
"""
import os
import re
import tempfile
import uuid
from pathlib import Path

# A unit test must never touch the network. It did: `mongomock.MongoClient.__init__` hands the
# URI to pymongo's own `parse_uri`, which for a `mongodb+srv://` host does a REAL DNS SRV
# lookup -- mongomock stubs the client, not the parsing. Measured 2026-08-14: 4.09 s per
# `Database()`, of which 4.08 s was `select.select` waiting on DNS, on EVERY test using the
# `mock_db` fixture. The suite could not finish at all offline: pytest's global faulthandler
# timeout killed the run around 4% with live pymongo DNS threads in the traceback.
#
# Point the URI at a plain host before `src.config` is imported. The value is never connected
# to -- mongomock intercepts the client -- it only has to parse without a lookup.
os.environ["DEVELOPMENT_MODE"] = "1"
os.environ["MONGO_URI_DEV"] = "mongodb://localhost:27017/pigeon_feed_test"

import pytest
import mongomock
from datetime import datetime, timezone

from src.database.db import Database
from src.database.schemas import JobSchema

# The process Temp ACL can be unreadable inside the Windows workspace sandbox. Several legacy
# tests call tempfile.mkdtemp() directly, so route the stdlib factory (without mutating global
# TEMP/TMP environment variables) to a writable repo-local test area.
_TEST_TEMP_ROOT = Path("tests/.generated/tmp").resolve()
_TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(_TEST_TEMP_ROOT)


def _sandbox_mkdtemp(suffix=None, prefix=None, dir=None):
    """tempfile.mkdtemp without the mode-0700 ACL translation that breaks this sandbox."""
    root = Path(dir or tempfile.tempdir)
    name = f"{prefix or 'tmp'}{uuid.uuid4().hex}{suffix or ''}"
    path = root / name
    path.mkdir(parents=True)
    return str(path)


tempfile.mkdtemp = _sandbox_mkdtemp


@pytest.fixture
def tmp_path(request):
    """Writable per-test directory that works under the Windows workspace sandbox.

    Pytest's standard fixture creates mode-0700 directories under the process Temp folder.
    Under CreateProcessAsUserW those directories can become inaccessible to the same test
    process. Keeping unique fixtures inside the repo preserves isolation without that ACL edge.
    Generated content is ignored by collection and may be cleared between runs.
    """
    name = re.sub(r"[^a-zA-Z0-9_.-]+", "-", request.node.name)[:70]
    path = Path("tests/.generated/tmp") / f"{name}-{uuid.uuid4().hex}"
    path.mkdir(parents=True)
    return path


@pytest.fixture(autouse=True)
def _no_outbound_alerts(monkeypatch):
    """No test may send a real alert. Autouse, so it cannot be forgotten.

    This is not hypothetical. `try_admin_alert` builds a real `BotApiClient`, which POSTs to
    `Config.BOT_SERVICE_URL` -- and in development that is `http://localhost:8000`, the bot
    service the founder actually runs. So every `pytest tests/unit` run pushed the suite's
    deliberately-broken fixtures to a real Telegram channel:

        SCRAPER BROKEN: linkedin   RuntimeError: worker exploded   <- tests/unit/adapters/
        SCRAPER BROKEN: indeed     KeyError                           test_jobspy_adapter.py

    Those were read as a live incident. That is the real damage: an alert channel carrying fake
    alerts is one you learn to ignore, and the next genuine "scraper broken" gets scrolled past.

    Blocked at `_send_request`, the single point where every alert leaves the process, so the
    formatting, the decision to alert, and the once-per-run suppression are all still exercised.
    A test that wants to assert an alert WAS raised patches `send_admin_alert` or the alert
    helper itself, which sits above this and is unaffected.
    """
    sent = []

    def _blocked(self, endpoint, payload):
        sent.append({"endpoint": endpoint, "payload": payload})
        return False

    # `src.notifier.admin_alerts` is imported eagerly because it is cheap and every alert goes
    # through it. `src.enrichment.service` is patched ONLY IF something already imported it --
    # importing it here would pull its heavy dependencies into the setup of all 1,800 tests and
    # hangs the suite, which is exactly what happened the first time this fixture was written.
    import sys

    from src.notifier import admin_alerts
    targets = [admin_alerts]
    already = sys.modules.get("src.enrichment.service")
    if already is not None:
        targets.append(already)

    for mod in targets:
        client = getattr(mod, "BotApiClient", None)
        if client is not None and hasattr(client, "_send_request"):
            monkeypatch.setattr(client, "_send_request", _blocked, raising=False)
    return sent


@pytest.fixture(autouse=True)
def _reset_db_singleton(monkeypatch):
    """Database is a process-wide singleton; reset it around every test for isolation.

    Every test also gets the in-memory client by default. Code under test that constructs
    `Database()` itself (for example the ATS adapter's detail-novelty lookup) otherwise dialled
    the placeholder URI above and hung until the CI timeout (PR #38, 2026-09-28). A test that
    installs its own client still overrides this.
    """
    monkeypatch.setattr("src.database.db.MongoClient", mongomock.MongoClient)
    # The SQLite listing memory is per Database instance; in memory, so every test starts empty.
    monkeypatch.setattr("src.config.Config.LISTING_DB_PATH", ":memory:", raising=False)
    # The archive is ON by default in production; a test that does not ask for it must not
    # write spool files into the repository. Archive tests switch it on with a temp folder.
    monkeypatch.setattr("src.config.Config.ARCHIVE_ENABLED", False, raising=False)
    Database._instance = None
    yield
    Database._instance = None


@pytest.fixture(autouse=True)
def _reset_phone_rates():
    """The adaptive per-(phone, board) rates are process-wide memory, like the proxy pool.
    Without a reset, a block reported in one test would slow the same phone label in the next."""
    from src.sources.phone_rates import reset_controller
    reset_controller()
    yield
    reset_controller()


@pytest.fixture
def mock_db(mocker):
    """In-memory Database backed by mongomock — real query behaviour, no external Mongo."""
    mocker.patch("src.database.db.MongoClient", mongomock.MongoClient)
    return Database()


class _ArchiveSpool:
    """What the listing archive wrote in a test: the spool files and their decoded records."""

    def __init__(self, root):
        self.root = root

    def files(self):
        return sorted(self.root.rglob("*.jsonl.gz"))

    def rows(self):
        import gzip
        import json
        found = []
        for path in self.files():
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                found.extend(json.loads(line) for line in handle)
        return found

    def items(self, kind=None):
        return [row["item"] for row in self.rows() if kind is None or row["kind"] == kind]


@pytest.fixture
def archive_spool(tmp_path, monkeypatch, mock_db):
    """The listing archive switched ON, writing to a temp folder (it is off in other tests)."""
    from src import archive
    monkeypatch.setattr("src.config.Config.ARCHIVE_ENABLED", True, raising=False)
    monkeypatch.setattr("src.config.Config.ARCHIVE_DIR", str(tmp_path / "archive"),
                        raising=False)
    for name, value in (("_retry", []), ("_retry_bytes", 0), ("_error_logged", False),
                        ("_upload_failing_since", None), ("_upload_alerted_at", None)):
        monkeypatch.setattr(archive, name, value)
    return _ArchiveSpool(tmp_path / "archive" / "pending-v2")


def set_listing_rows(db, _key=None, **values):
    """Test-only: set columns on listing-memory rows -- one (`_key`) or all -- e.g. to age a
    listing or clear a clock. Datetimes are stored as epoch milliseconds, like the store does.
    """
    from src.database.listing_memory import _blob
    params = [int(v.timestamp() * 1000) if isinstance(v, datetime) else v
              for v in values.values()]
    sets = ", ".join(f"{name} = ?" for name in values)
    where = ""
    if _key is not None:
        where, params = " WHERE key = ?", params + [_blob(_key)]
    with db.listings._lock:
        db.listings._conn.execute(f"UPDATE listing_memory SET {sets}{where}", params)


def only_listing(db):
    """Test-only: the single listing-memory row, decoded."""
    rows = db.listings._conn.execute("SELECT key FROM listing_memory").fetchall()
    assert len(rows) == 1, f"expected one listing row, found {len(rows)}"
    from src.database.listing_memory import _unblob
    return db.listings.row(_unblob(rows[0]["key"]))


def make_job(**overrides):
    """Factory for a valid JobSchema. Pass `_id` for the id; override any other field."""
    data = dict(
        _id="job-1",
        title="Software Engineer",
        job_url="https://example.com/job-1",
        source_url="https://rss.example.com/1",
        source="lever",
        category="software engineering and development",
        published_time=datetime.now(timezone.utc),
        status="pending",
    )
    data.update(overrides)
    return JobSchema(**data)
