"""Shared test fixtures + factories for the feed (jobs) test suite.

Auto-discovered by pytest (tests/conftest.py). Provides:
  - `_reset_db_singleton` (autouse): isolates the process-wide Database singleton per test
  - `mock_db`: an in-memory Database backed by mongomock (real query behaviour, no Mongo)
  - `make_job(**overrides)`: factory for a valid JobSchema
"""
import os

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


def _teach_mongomock_the_sort_kwarg():
    """Let mongomock accept the `sort` keyword pymongo now sends on every bulk update.

    pymongo 4.10 added a `sort` parameter to `UpdateOne`, and `UpdateOne._add_to_bulk` passes
    it UNCONDITIONALLY -- `sort=self._sort`, None or not -- to the bulk builder. mongomock's
    `BulkOperationBuilder.add_update()` signature still stops at `hint`, so every
    `bulk_write([UpdateOne(...)])` against a mongomock collection raises:

        TypeError: add_update() got an unexpected keyword argument 'sort'

    Both versions are the ones uv.lock pins (pymongo 4.17.0, mongomock 4.3.0), and 4.3.0 is
    the newest mongomock there is -- so this cannot be fixed by bumping. It is a gap in the
    test double, not a defect in either library and not in our code: `db.add_jobs` never passes
    `sort` itself.

    Fixed HERE rather than the two alternatives, both of which are worse:
      * Pinning pymongo below 4.10 would downgrade a PRODUCTION dependency to satisfy a test
        double.
      * Changing `add_jobs` to avoid `UpdateOne` would distort real code around a stub.

    Drop this shim once mongomock ships the parameter; the `hasattr` guard below makes it a
    no-op the moment it does, so it cannot silently mask a future signature change.
    """
    from mongomock.collection import BulkOperationBuilder
    import inspect

    if "sort" in inspect.signature(BulkOperationBuilder.add_update).parameters:
        return                       # mongomock caught up -- nothing to patch

    original = BulkOperationBuilder.add_update

    def add_update(self, *args, **kwargs):
        # Drop ONLY `sort`, and only when it carries no instruction. A real sort would change
        # which document an upsert matches, so silently discarding one would make the stub lie
        # about behaviour the test is asserting on.
        if kwargs.get("sort") is None:
            kwargs.pop("sort", None)
        return original(self, *args, **kwargs)

    BulkOperationBuilder.add_update = add_update


_teach_mongomock_the_sort_kwarg()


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
def _fake_embedder():
    """No unit test may load the real ONNX model. Autouse, so it cannot be forgotten.

    Embedding moved INLINE into `pipeline.ingest` on 2026-08-09, which means every test that
    ingests anything now reaches the embedder. Without this the suite downloads a 69 MB model on
    a cold CI runner and then runs real inference on every ingest test -- slow, and a network
    dependency in a unit suite.

    The fake is DETERMINISTIC and text-dependent: the same text always gives the same vector, and
    different texts give different ones. So a test can still assert "this row got a vector" and
    "these two rows got different vectors", which is all any unit test here needs.

    Tests that must exercise the real wiring install their own double via `set_embedder` (the
    contract tests do) -- this fixture is function-scoped, so it re-installs itself afterwards
    and one test's `set_embedder(None)` cannot leak the real model into the next.
    """
    import hashlib

    from src.pipeline import embed as _embed

    def fake(texts):
        out = []
        for t in texts:
            h = hashlib.sha256((t or "").encode()).digest()
            # stretch 32 bytes to EMBED_DIM floats in [-1, 1], deterministic per text
            raw = (h * ((_embed.EMBED_DIM // len(h)) + 1))[:_embed.EMBED_DIM]
            out.append([(b - 127.5) / 127.5 for b in raw])
        return out

    _embed.set_embedder(fake)
    yield fake
    _embed.set_embedder(None)


@pytest.fixture(autouse=True)
def _reset_db_singleton():
    """Database is a process-wide singleton; reset it around every test for isolation."""
    Database._instance = None
    yield
    Database._instance = None


@pytest.fixture
def mock_db(mocker):
    """In-memory Database backed by mongomock — real query behaviour, no external Mongo."""
    mocker.patch("src.database.db.MongoClient", mongomock.MongoClient)
    return Database()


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
