"""Every fetched row must end up in exactly one bucket.

Without this, a source that starts emitting rubbish looks the same as a source that has gone
quiet: `fetched` stays high, `candidates` falls, and the difference is reported nowhere.
Measured on one real niche run before the fix: 619 fetched, 357 candidates, 83 counted as
dropped -- 179 rows (28.9%) vanished with no counter.
"""
from datetime import datetime, timezone

from src.adapters.base import RawJob
from src.pipeline.pipeline import ingest

NOW = datetime(2026, 8, 14, tzinfo=timezone.utc)


class _FakeDB:
    """Same shape as tests/unit/pipeline/test_pipeline.py: within-batch collapse, first wins."""
    def __init__(self, existing_keys=()):
        self.existing = set(existing_keys)
        self.added = None

    def add_jobs(self, schemas):
        self.added = list(schemas)
        return len(self.added)

    def dedup_and_ledger(self, schemas, now=None, gap_days=None):
        within, keyless = {}, []
        for s in schemas:
            k = getattr(s, "dedup_key", None)
            if not k:
                keyless.append(s)
                continue
            within.setdefault(k, s)
        survivors, reposts = list(keyless), 0
        for k, s in within.items():
            if k in self.existing:
                reposts += 1
            else:
                survivors.append(s)
        return survivors, reposts


def _raw(**kw):
    base = dict(title="Software Engineer", url="https://x/1", company="Acme",
                location="Bengaluru, India", source="greenhouse.io", source_tag="board", extra="")
    base.update(kw)
    return RawJob(**base)


def _ingest(rows, db=None):
    return ingest(rows, db=db or _FakeDB(), now=NOW, deliverable=False)


def test_the_funnel_reconciles_exactly():
    """The property that matters: nothing may leave without being counted."""
    rows = [
        _raw(url="https://x/1"),                        # kept
        _raw(url="https://x/2", title="Data Analyst"),  # kept
        _raw(url="", title="No URL"),                   # blank
        _raw(url="https://x/3", title=""),              # blank
        _raw(url="https://x/1"),                        # duplicate url within the batch
        _raw(url="https://x/4", title="Plumber"),       # kept since 2026-09-04
    ]
    s = _ingest(rows)

    assert s["fetched"] == 6
    assert s["candidates"] + sum(s["dropped"].values()) == s["fetched"]
    assert s["dropped"]["blank"] == 2
    assert s["dropped"]["dupe_url"] == 1
    assert "nontech" not in s["dropped"]      # the category gate is gone
    assert s["candidates"] == 3               # the plumber is supply now, not noise


def test_blank_and_duplicate_are_counted_separately():
    """They are different problems. A blank title is a broken parser; a repeated URL is a
    source listing the same job twice. Merging them would hide whichever is smaller."""
    s = _ingest([_raw(url=""), _raw(url="https://x/9"), _raw(url="https://x/9")])
    assert s["dropped"]["blank"] == 1
    assert s["dropped"]["dupe_url"] == 1


def test_unique_is_the_post_dedup_count():
    """`unique` used to be set to `candidates`, so `unique + deduped == candidates` was false
    by construction and the panel showed a pre-dedup number under a post-dedup label."""
    rows = [_raw(url="https://x/1"), _raw(url="https://x/2", title="QA Engineer")]
    s = _ingest(rows)
    assert s["unique"] + s["deduped"] == s["candidates"]


def test_an_empty_batch_reconciles_too():
    s = _ingest([])
    assert s["fetched"] == 0
    assert s["candidates"] == 0
    assert sum(s["dropped"].values()) == 0


def test_every_row_blank_is_still_balanced():
    s = _ingest([_raw(url=""), _raw(title=""), _raw(url="", title="")])
    assert s["dropped"]["blank"] == 3
    assert s["candidates"] + sum(s["dropped"].values()) == s["fetched"] == 3
