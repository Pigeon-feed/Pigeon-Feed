"""Listing memory: the feed's per-listing history, in SQLite on the OCI volume.

Until 2026-09-30 this lived in two Atlas collections, `source_listings` and `seen_jobs`. Atlas M0
counts UNCOMPRESSED data plus indexes against its 512 MB, and the feed sees ~100,000 new listings
a day, so 60 days of listing memory could never fit there (measured: 169k rows = 205 MB after one
day). Only the feed reads this memory, so it moved next to the board registry on the persistent
`/app/data` volume.

`seen_jobs` was merged in here. Since the Phase-2 identity work it was keyed by
`source_listing_key` -- the same key as `source_listings` -- and the only field anything read was
`last_delivery_eligible_at`. That is now one column on the listing row.

One row per source listing. What each part answers:

  * `processed_fp` / `processed_at`   was this exact listing content already stored as a job?
  * `material`                        did title/location/URL/date change? (skip or redo detail)
  * `last_observed` + gap             did it come back after LEDGER_GAP_DAYS? (new episode)
  * `rejected`                        was it first seen stale/foreign/unknown? (age laundering)
  * `delivery_identity`               is the same employer opening already active elsewhere?
  * `delivery_eligible_at`            the old `seen_jobs` delivery clock (repost suppression)

Rows are slim on purpose. A listing that was never stored as a job keeps only its key, clocks,
last decision and the `rejected` flag, and it is forgotten LISTING_UNPROCESSED_TTL_DAYS after it
was last seen. A processed listing is kept SOURCE_LISTING_TTL_DAYS after it was last seen, which
must stay above LEDGER_GAP_DAYS because the repost and new-episode rules read it up to that gap.

Keys (64-hex sha256) and fingerprints are stored as 32-byte BLOBs, and the six material fields as
short hashes: only equality is ever asked of them.

Every read treats `expires <= now` as absent, so behaviour does not depend on when the purge last
ran. Every write that could touch an expired-but-not-yet-purged row deletes it first, so an old
row can never come back to life with its old state -- that is what Mongo's TTL guaranteed.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.config import Config, logger

# The six listing fields whose change means "fetch the description again". Order is the storage
# order of the `material` column and must never change without a migration.
MATERIAL_FIELDS = ("raw_title", "raw_location", "raw_job_type", "work_mode",
                   "source_posted_value", "raw_url")
_MATERIAL_HASH_CHARS = 12

# Decisions that end a listing's journey before storage. A never-processed listing that received
# one of these is marked `rejected`; if it later shows up fresh, it is treated as an age-laundered
# repost (material_revision), exactly as before the move.
TERMINAL_DECISIONS = frozenset({"identity_unresolved", "non_india", "location_unknown",
                                "no_date", "stale"})

_BATCH = 500

_DDL = """
CREATE TABLE IF NOT EXISTS listing_memory (
  key                  BLOB PRIMARY KEY,
  source               TEXT,
  first_observed       INTEGER NOT NULL,
  last_observed        INTEGER NOT NULL,
  expires              INTEGER NOT NULL,
  last_decision        TEXT,
  rejected             INTEGER NOT NULL DEFAULT 0,
  material             TEXT,
  delivery_identity    TEXT,
  processed_at         INTEGER,
  processed_fp         BLOB,
  pending_episode      TEXT,
  episode_claim        TEXT,
  active_episode       TEXT,
  episode_number       INTEGER NOT NULL DEFAULT 1,
  revision_number      INTEGER NOT NULL DEFAULT 0,
  delivery_eligible_at INTEGER
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS listing_memory_expires ON listing_memory(expires);
CREATE INDEX IF NOT EXISTS listing_memory_identity
  ON listing_memory(delivery_identity, processed_at)
  WHERE delivery_identity IS NOT NULL AND processed_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS archive_seen (
  key      BLOB PRIMARY KEY,
  fp       BLOB NOT NULL,
  expires  INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS archive_seen_expires ON archive_seen(expires);
CREATE TABLE IF NOT EXISTS listing_memory_meta (
  name   TEXT PRIMARY KEY,
  value  TEXT
);
"""


# ---------------------------------------------------------------------------------- encoding
def _ms(dt: datetime) -> int:
    """Epoch milliseconds, truncated like BSON dates, so boundary comparisons match Mongo's."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _dt(ms):
    return None if ms is None else datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


_HEX = frozenset("0123456789abcdef")


def _blob(value) -> bytes | str | None:
    """Lower-case 64-hex digests become 32 raw bytes (a BLOB); anything else stays TEXT.

    SQLite keeps the two storage classes apart -- a BLOB never equals a TEXT -- so the type
    itself says how to read a value back. (A marker byte would not: 1 in 256 digests starts with
    0x00, and the first version mistook those for text. Found replaying production rows.)
    """
    if value is None:
        return None
    text = str(value)
    if len(text) == 64 and _HEX.issuperset(text):
        return bytes.fromhex(text)
    return text


def _unblob(value) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return bytes(value).hex()


def _normalized(value) -> str:
    return " ".join(str(value or "").casefold().split())


def _material(item) -> str:
    return "".join(
        hashlib.blake2b(_normalized(item.get(field)).encode("utf-8"),
                        digest_size=_MATERIAL_HASH_CHARS // 2).hexdigest()
        for field in MATERIAL_FIELDS)


def _material_part(material, field) -> str:
    """The stored hash of one field. A row with no material behaves like all fields empty."""
    if not material:
        return _material({})[:_MATERIAL_HASH_CHARS]
    index = MATERIAL_FIELDS.index(field)
    return material[index * _MATERIAL_HASH_CHARS:(index + 1) * _MATERIAL_HASH_CHARS]


def _stored_identity(key, delivery_identity):
    """`listing:<key>` is derivable from the key, so it is not stored."""
    if not delivery_identity or delivery_identity == f"listing:{key}":
        return None
    return str(delivery_identity)


def _days_ms(days) -> int:
    return int(float(days) * 86400 * 1000)


class ListingMemory:
    """Thread-safe SQLite store. One connection, one reentrant lock, WAL.

    The feed's ingest threads call this concurrently (one per source run). SQLite has a single
    writer anyway, so a process-wide lock costs nothing and makes every read-decide-write
    sequence below atomic -- stricter than the Mongo version, which was not.
    """

    def __init__(self, path=None):
        self.path = str(path or getattr(Config, "LISTING_DB_PATH", "data/listings.db"))
        self._lock = threading.RLock()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30,
                                     isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
            # Cap the WAL file after checkpoints. Without it the WAL keeps its high-water size
            # on disk, and constant writes can grow it far beyond the database itself.
            self._conn.execute("PRAGMA journal_size_limit=67108864")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        # 16 MiB page cache (default ~2 MiB). The box is short of RAM, so this is deliberately
        # small; it keeps the hot index pages of a busy batch in process memory instead of
        # re-reading them from the OS cache, which swap pressure keeps evicting.
        self._conn.execute(
            f"PRAGMA cache_size=-{int(getattr(Config, 'LISTING_DB_CACHE_KIB', 16384))}")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.executescript(_DDL)

    # ------------------------------------------------------------------ config
    @staticmethod
    def _processed_ttl_ms():
        return _days_ms(getattr(Config, "SOURCE_LISTING_TTL_DAYS", 60))

    @staticmethod
    def _unprocessed_ttl_ms():
        return _days_ms(getattr(Config, "LISTING_UNPROCESSED_TTL_DAYS", 7))

    def _expiry_sql(self):
        """Expiry from the row's own processed state, evaluated inside the UPDATE (race-free)."""
        return (f"(:now + CASE WHEN processed_at IS NULL THEN {self._unprocessed_ttl_ms()} "
                f"ELSE {self._processed_ttl_ms()} END)")

    @staticmethod
    def _touch_ms():
        return int(float(getattr(Config, "LISTING_TOUCH_MIN_HOURS", 6)) * 3600 * 1000)

    def _unchanged_recent(self, row, now_ms, decision, **values):
        """True when writing this observation would change nothing that matters.

        Every poll used to rewrite every row it saw -- about 150,000 upserts a day, each a WAL
        append -- although for most listings only `last_observed` moved. `last_observed` feeds
        only day-scale rules (7/60-day expiry, the 45-day gap), so refreshing it at most every
        LISTING_TOUCH_MIN_HOURS changes those rules by hours at most. Anything else that differs
        (decision, material fields, identity, rejection) is always written at once.
        """
        if row is None or row["last_decision"] != decision:
            return False
        if now_ms - int(row["last_observed"] or 0) >= self._touch_ms():
            return False
        return all(row[name] == value for name, value in values.items())

    @staticmethod
    def _note_skipped(op, count):
        if count:
            try:
                from src import metrics
                metrics.listing_memory_writes_skipped.labels(op).inc(count)
            except Exception:
                pass

    # ------------------------------------------------------------------ plumbing
    def _txn(self):
        return _Transaction(self._conn)

    @contextmanager
    def _timed(self, op):
        """Wall time of one store operation, by bounded op name (feed_sqlite_op_seconds)."""
        started = time.perf_counter()
        try:
            yield
        finally:
            try:
                from src import metrics
                metrics.record_sqlite_op("listing_memory", op, time.perf_counter() - started)
            except Exception:
                pass

    def _rows(self, keys, now_ms, columns="*"):
        """Unexpired rows for `keys`, keyed by the original text key."""
        found = {}
        keys = [k for k in dict.fromkeys(str(k) for k in keys if k)]
        for offset in range(0, len(keys), _BATCH):
            chunk = keys[offset:offset + _BATCH]
            original = {_blob(k): k for k in chunk}
            marks = ",".join("?" * len(chunk))
            for row in self._conn.execute(
                    f"SELECT {columns} FROM listing_memory WHERE key IN ({marks}) AND expires > ?",
                    list(original) + [now_ms]):
                found[original[row["key"]]] = row
        return found

    def _drop_expired(self, keys, now_ms):
        keys = [k for k in dict.fromkeys(str(k) for k in keys if k)]
        for offset in range(0, len(keys), _BATCH):
            chunk = keys[offset:offset + _BATCH]
            marks = ",".join("?" * len(chunk))
            self._conn.execute(
                f"DELETE FROM listing_memory WHERE key IN ({marks}) AND expires <= ?",
                [_blob(k) for k in chunk] + [now_ms])

    # ------------------------------------------------------------------ detail novelty
    def filter_detail_candidates(self, candidates, *, now=None):
        """Keys that still need a detail request. See Database.filter_detail_candidates."""
        now = now or datetime.now(timezone.utc)
        now_ms = _ms(now)
        candidates = [c for c in (candidates or ()) if c.get("source_listing_key")]
        needed = set()
        skipped = 0
        with self._timed("detail_filter"), self._lock, self._txn():
            existing = self._rows([c["source_listing_key"] for c in candidates], now_ms,
                                  "key, processed_at, material, last_decision, last_observed")
            self._drop_expired([c["source_listing_key"] for c in candidates], now_ms)
            for item in candidates:
                key = str(item["source_listing_key"])
                row = existing.get(key)
                material = _material(item)
                changed = False
                if row is not None and row["processed_at"] is not None:
                    changed = any(
                        _material_part(row["material"], field) != _material_part(material, field)
                        for field in MATERIAL_FIELDS if field in item)
                requires_detail = row is None or row["processed_at"] is None or changed
                if requires_detail:
                    needed.add(key)
                decision = "detail_required" if requires_detail else "unchanged"
                if self._unchanged_recent(row, now_ms, decision, material=material):
                    skipped += 1
                    continue
                self._conn.execute(
                    f"""INSERT INTO listing_memory
                          (key, source, first_observed, last_observed, expires, last_decision,
                           material)
                        VALUES (:key, :source, :now, :now, :now + {self._unprocessed_ttl_ms()},
                                :decision, :material)
                        ON CONFLICT(key) DO UPDATE SET
                          source = :source, last_observed = :now, last_decision = :decision,
                          material = :material, expires = {self._expiry_sql()}""",
                    {"key": _blob(key), "source": item.get("source"), "now": now_ms,
                     "decision": decision, "material": material})
        self._note_skipped("detail_filter", skipped)
        return needed

    # ------------------------------------------------------------------ ingest novelty
    def classify_listing_stubs(self, stubs, *, now=None):
        """One bulk novelty read and one bulk observation write. See Database docstring."""
        now = now or datetime.now(timezone.utc)
        now_ms = _ms(now)
        stubs = list(stubs or ())
        gap_ms = _days_ms(getattr(Config, "LEDGER_GAP_DAYS", 45))
        keys = [s["source_listing_key"] for s in stubs if s.get("source_listing_key")]
        decisions = {}
        episode_retried = 0
        skipped = 0
        with self._timed("classify"), self._lock, self._txn():
            existing = self._rows(
                keys, now_ms,
                "key, processed_at, processed_fp, last_observed, rejected, pending_episode, "
                "last_decision, material, delivery_identity")
            active_delivery = self._active_identities(
                {s.get("delivery_identity") for s in stubs if s.get("delivery_identity")},
                since_ms=now_ms - gap_ms, now_ms=now_ms)
            self._drop_expired(keys, now_ms)

            for stub in stubs:
                key = stub.get("source_listing_key")
                observation_key = key or stub.get("observation_key")
                previous = existing.get(str(key)) if key else None
                # A row that was never stored as a job and never rejected is a listing whose
                # first attempt did not finish: the detail path wrote it before its description
                # arrived, or the job write failed. It is still new. (Before 2026-09-30 such a
                # row made every later sighting a "material_revision" of a job that did not
                # exist, so it was never stored: 849 LinkedIn/SmartRecruiters/Greenhouse/Workday
                # listings in one day.)
                unfinished = (previous is not None and previous["processed_at"] is None
                              and not previous["rejected"])
                if stub.get("identity_status") != "resolved":
                    decision = "identity_unresolved"
                elif stub.get("india_eligibility") == "ineligible":
                    decision = "non_india"
                elif stub.get("india_eligibility") != "eligible":
                    decision = "location_unknown"
                elif stub.get("freshness_decision") == "no_date":
                    decision = "no_date"
                elif stub.get("freshness_decision") != "fresh":
                    decision = "stale"
                elif previous is None or unfinished:
                    delivery_identity = stub.get("delivery_identity")
                    if delivery_identity in active_delivery and stub.get("opening_id"):
                        decision = "confirmed_same_opening"
                    elif delivery_identity in active_delivery and stub.get("campaign_episode_id"):
                        decision = "confirmed_repost_campaign"
                    else:
                        decision = "new"
                        if delivery_identity:
                            active_delivery.add(delivery_identity)
                elif previous["pending_episode"]:
                    # A transition is not complete until add_jobs has durably recreated the job
                    # and committed this pending episode.
                    decision = "new_episode"
                elif previous["last_observed"] < now_ms - gap_ms:
                    decision = "new_episode"
                elif (previous["processed_fp"] is not None
                      and _unblob(previous["processed_fp"]) == stub.get("summary_fingerprint")):
                    decision = "unchanged"
                else:
                    decision = "material_revision"
                decisions[observation_key] = decision
                if not key:
                    continue

                processed = previous is not None and previous["processed_at"] is not None
                params = {"key": _blob(key), "source": stub.get("source"), "now": now_ms,
                          "decision": decision}
                if decision in TERMINAL_DECISIONS and not processed:
                    # Slim row: the listing was never stored. Only its key, clocks and the
                    # rejection matter later (age-laundering and new-episode rules).
                    if self._unchanged_recent(previous, now_ms, decision, rejected=1):
                        skipped += 1
                        continue
                    self._conn.execute(
                        f"""INSERT INTO listing_memory
                              (key, source, first_observed, last_observed, expires,
                               last_decision, rejected)
                            VALUES (:key, :source, :now, :now,
                                    :now + {self._unprocessed_ttl_ms()}, :decision, 1)
                            ON CONFLICT(key) DO UPDATE SET
                              source = :source, last_observed = :now, last_decision = :decision,
                              rejected = CASE WHEN processed_at IS NULL THEN 1 ELSE rejected END,
                              expires = {self._expiry_sql()}""", params)
                    continue

                params.update({
                    "material": _material(stub),
                    "identity": _stored_identity(key, stub.get("delivery_identity")),
                    "pending": None,
                })
                if decision != "new_episode" and self._unchanged_recent(
                        previous, now_ms, decision, material=params["material"],
                        delivery_identity=params["identity"]):
                    skipped += 1
                    continue
                if decision == "new_episode":
                    pending = previous["pending_episode"] if previous is not None else None
                    if pending:
                        episode_retried += 1
                    else:
                        seed = "|".join((
                            str(key),
                            str(previous["last_observed"] if previous is not None else ""),
                            str(stub.get("summary_fingerprint") or ""),
                        ))
                        pending = "episode:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()
                    params["pending"] = pending
                self._conn.execute(
                    f"""INSERT INTO listing_memory
                          (key, source, first_observed, last_observed, expires, last_decision,
                           material, delivery_identity, pending_episode)
                        VALUES (:key, :source, :now, :now, :now + {self._unprocessed_ttl_ms()},
                                :decision, :material, :identity, :pending)
                        ON CONFLICT(key) DO UPDATE SET
                          source = :source, last_observed = :now, last_decision = :decision,
                          material = :material, delivery_identity = :identity,
                          pending_episode = COALESCE(:pending, pending_episode),
                          expires = {self._expiry_sql()}""", params)
        if episode_retried:
            try:
                from src import metrics
                metrics.listing_storage_dispositions.labels(
                    "episode_transition_retried").inc(episode_retried)
            except Exception:
                pass
        self._note_skipped("classify", skipped)
        return decisions

    def _active_identities(self, identities, *, since_ms, now_ms):
        """Identities with a listing processed at or after `since_ms`."""
        active = set()
        listing_keys, stored = [], []
        for identity in identities:
            if identity.startswith("listing:"):
                listing_keys.append(identity[len("listing:"):])
            else:
                stored.append(identity)
        for key, row in self._rows(listing_keys, now_ms, "key, processed_at, delivery_identity") \
                .items():
            # `listing:<key>` is stored as NULL; a row whose identity is an opening/campaign
            # does not carry the listing identity any more.
            if (row["processed_at"] is not None and row["processed_at"] >= since_ms
                    and row["delivery_identity"] is None):
                active.add(f"listing:{key}")
        for offset in range(0, len(stored), _BATCH):
            chunk = stored[offset:offset + _BATCH]
            marks = ",".join("?" * len(chunk))
            for row in self._conn.execute(
                    f"""SELECT DISTINCT delivery_identity FROM listing_memory
                        WHERE delivery_identity IN ({marks}) AND processed_at >= ?
                          AND expires > ?""", chunk + [since_ms, now_ms]):
                active.add(row["delivery_identity"])
        return active

    def mark_processed(self, schemas, *, now=None):
        now_ms = _ms(now or datetime.now(timezone.utc))
        with self._timed("mark_processed"), self._lock, self._txn():
            for schema in schemas or ():
                key = getattr(schema, "source_listing_key", None)
                fingerprint = getattr(schema, "summary_fingerprint", None)
                decision = getattr(schema, "listing_decision", None)
                # new_episode is committed atomically with its durable job transition in
                # add_jobs. Repeating it here would double-increment the revision.
                if not key or not fingerprint or decision == "new_episode":
                    continue
                self._conn.execute(
                    f"""UPDATE listing_memory SET
                          processed_fp = :fp, processed_at = :now, last_decision = :decision,
                          revision_number = revision_number + :bump,
                          expires = MAX(expires, :now + {self._processed_ttl_ms()})
                        WHERE key = :key AND expires > :now""",
                    {"fp": _blob(fingerprint), "now": now_ms, "decision": decision,
                     "bump": 1 if decision in {"new", "material_revision"} else 0,
                     "key": _blob(key)})

    # ------------------------------------------------------------------ episodes
    def pending_episode(self, key, *, now=None):
        now_ms = _ms(now or datetime.now(timezone.utc))
        with self._lock:
            row = self._rows([key], now_ms, "key, pending_episode").get(str(key))
        return row["pending_episode"] if row is not None else None

    def claim_episode(self, key, episode_id, *, now=None):
        """Atomic election: True only for the one caller that installed the claim."""
        now_ms = _ms(now or datetime.now(timezone.utc))
        with self._lock:
            cursor = self._conn.execute(
                """UPDATE listing_memory SET episode_claim = :episode
                   WHERE key = :key AND pending_episode = :episode AND expires > :now
                     AND (episode_claim IS NULL OR episode_claim != :episode)""",
                {"episode": episode_id, "key": _blob(key), "now": now_ms})
            return cursor.rowcount == 1

    def episode_state(self, key, *, now=None):
        now_ms = _ms(now or datetime.now(timezone.utc))
        with self._lock:
            row = self._rows([key], now_ms, "key, pending_episode, episode_claim").get(str(key))
        if row is None:
            return {}
        return {"pending_episode_id": row["pending_episode"],
                "episode_transition_claim_id": row["episode_claim"]}

    def finalize_episode(self, key, episode_id, fingerprint, *, now=None):
        now_ms = _ms(now or datetime.now(timezone.utc))
        with self._lock:
            cursor = self._conn.execute(
                f"""UPDATE listing_memory SET
                      active_episode = :episode, processed_fp = :fp, processed_at = :now,
                      last_decision = 'new_episode', pending_episode = NULL,
                      episode_claim = NULL, episode_number = episode_number + 1,
                      revision_number = revision_number + 1,
                      expires = MAX(expires, :now + {self._processed_ttl_ms()})
                    WHERE key = :key AND pending_episode = :episode
                      AND episode_claim = :episode AND expires > :now""",
                {"episode": episode_id, "fp": _blob(fingerprint), "now": now_ms,
                 "key": _blob(key)})
            return cursor.rowcount == 1

    # ------------------------------------------------------------------ delivery clock
    def delivery_eligible_at(self, keys, *, now=None):
        """{key: last delivery-eligible sighting} -- the former `seen_jobs` read."""
        now_ms = _ms(now or datetime.now(timezone.utc))
        with self._timed("delivery_clock_read"), self._lock:
            rows = self._rows(keys, now_ms, "key, delivery_eligible_at")
        return {key: _dt(row["delivery_eligible_at"]) for key, row in rows.items()}

    def record_delivery_eligible(self, keys, *, now=None):
        """Advance the delivery clock for `keys` (rows whose storage action succeeded)."""
        now_ms = _ms(now or datetime.now(timezone.utc))
        keys = [str(k) for k in dict.fromkeys(keys or ()) if k]
        if not keys:
            return
        with self._timed("delivery_clock_write"), self._lock, self._txn():
            self._drop_expired(keys, now_ms)
            for key in keys:
                self._conn.execute(
                    f"""INSERT INTO listing_memory
                          (key, first_observed, last_observed, expires, delivery_eligible_at)
                        VALUES (:key, :now, :now, :now + {self._processed_ttl_ms()}, :now)
                        ON CONFLICT(key) DO UPDATE SET
                          delivery_eligible_at = :now,
                          expires = MAX(expires, :now + {self._processed_ttl_ms()})""",
                    {"key": _blob(key), "now": now_ms})

    # ------------------------------------------------------------------ archive dedup
    def archive_changed(self, items, *, now=None):
        """Keys from [(key, fingerprint_bytes)] whose archive fingerprint is new or changed.

        Read-only. The caller writes those rows to the archive and only then calls
        `archive_remember`, so a failed write is retried instead of being skipped for
        ARCHIVE_DEDUP_DAYS.
        """
        now_ms = _ms(now or datetime.now(timezone.utc))
        items = list(dict((str(k), bytes(fp)) for k, fp in items if k).items())
        changed = set()
        with self._timed("archive_check"), self._lock:
            for offset in range(0, len(items), _BATCH):
                chunk = items[offset:offset + _BATCH]
                marks = ",".join("?" * len(chunk))
                known = {row["key"]: bytes(row["fp"]) for row in self._conn.execute(
                    f"SELECT key, fp FROM archive_seen WHERE key IN ({marks}) AND expires > ?",
                    [_blob(k) for k, _ in chunk] + [now_ms])}
                changed.update(key for key, fp in chunk if known.get(_blob(key)) != fp)
        return changed

    def archive_remember(self, items, *, now=None):
        """Remember [(key, fingerprint_bytes)] as archived. A remembered listing is archived again
        only when its content changes or ARCHIVE_DEDUP_DAYS pass, so an open listing is
        re-snapshotted at most that often instead of on every poll."""
        now_ms = _ms(now or datetime.now(timezone.utc))
        expires = now_ms + _days_ms(getattr(Config, "ARCHIVE_DEDUP_DAYS", 14))
        rows = [(_blob(k), bytes(fp), expires) for k, fp in dict(
            (str(k), fp) for k, fp in items if k).items()]
        if not rows:
            return
        with self._timed("archive_remember"), self._lock, self._txn():
            self._conn.executemany(
                """INSERT INTO archive_seen (key, fp, expires) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET fp = excluded.fp, expires = excluded.expires""",
                rows)

    # ------------------------------------------------------------------ housekeeping
    def purge_expired(self, *, now=None, batch=5000, max_batches=200):
        """Delete expired rows in small batches, releasing the lock between batches."""
        now_ms = _ms(now or datetime.now(timezone.utc))
        deleted = 0
        started = time.perf_counter()
        for table in ("listing_memory", "archive_seen"):
            for _ in range(max_batches):
                with self._lock:
                    cursor = self._conn.execute(
                        f"""DELETE FROM {table} WHERE key IN (
                              SELECT key FROM {table} WHERE expires <= ? LIMIT ?)""",
                        (now_ms, batch))
                deleted += cursor.rowcount
                if cursor.rowcount < batch:
                    break
        if self.path != ":memory:":
            try:
                with self._lock:
                    # Fold the WAL back into the database and truncate it (journal_size_limit
                    # caps what remains). Hourly, so the WAL cannot grow for days.
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        try:
            from src import metrics
            metrics.record_sqlite_op("listing_memory", "purge", time.perf_counter() - started)
        except Exception:
            pass
        return deleted

    def row(self, key):
        """One row, decoded, including an expired one (diagnostics and tests). None if absent."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM listing_memory WHERE key = ?",
                                     (_blob(key),)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["key"] = _unblob(row["key"])
        out["processed_fp"] = _unblob(row["processed_fp"])
        for name in ("first_observed", "last_observed", "expires", "processed_at",
                     "delivery_eligible_at"):
            out[name] = _dt(row[name])
        return out

    def count(self):
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM listing_memory").fetchone()[0]

    def stats(self):
        with self._lock:
            rows = self._conn.execute("SELECT COUNT(*) FROM listing_memory").fetchone()[0]
            archived = self._conn.execute("SELECT COUNT(*) FROM archive_seen").fetchone()[0]
        def size(path):
            return os.path.getsize(path) if self.path != ":memory:" and os.path.exists(path) else 0
        return {"rows": rows, "archive_rows": archived, "bytes": size(self.path),
                "wal_bytes": size(self.path + "-wal")}

    def backup_to(self, target_path):
        """Consistent online copy (sqlite3 backup API) to `target_path`.

        Uses a separate read connection: under WAL it sees one consistent snapshot while ingest
        keeps writing, so a copy of a few hundred MB never holds the store's lock.
        """
        Path(target_path).parent.mkdir(parents=True, exist_ok=True)
        if self.path == ":memory:":
            with self._lock, closing(sqlite3.connect(str(target_path))) as target:
                self._conn.backup(target)
            return target_path
        with closing(sqlite3.connect(self.path, timeout=30)) as source, \
                closing(sqlite3.connect(str(target_path))) as target:
            source.backup(target, pages=2048)
        return target_path

    def get_meta(self, name):
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM listing_memory_meta WHERE name = ?", (name,)).fetchone()
        return row["value"] if row is not None else None

    def set_meta(self, name, value):
        with self._lock:
            self._conn.execute(
                """INSERT INTO listing_memory_meta (name, value) VALUES (?, ?)
                   ON CONFLICT(name) DO UPDATE SET value = excluded.value""", (name, str(value)))

    # ------------------------------------------------------------------ one-time migration
    def import_from_mongo(self, source_listings, seen_jobs, *, now=None, batch=1000,
                          pause_s=0.05):
        """Copy the Atlas listing memory once. INSERT OR IGNORE: a live row always wins.

        Runs in a background thread after the first boot of this version. Until it finishes, a
        listing not yet copied looks new -- the job itself is still protected by its `_id` in
        `jobs`, so the worst case is one extra detail request, not a duplicate push.
        """
        import time as _time
        if self.get_meta("mongo_import_done"):
            return 0
        now_ms = _ms(now or datetime.now(timezone.utc))
        processed_ttl, unprocessed_ttl = self._processed_ttl_ms(), self._unprocessed_ttl_ms()
        copied = 0
        projection = {"_id": 0, "revision_history": 0}
        pending_rows = []

        def flush():
            nonlocal copied
            if not pending_rows:
                return
            with self._lock, self._txn():
                self._conn.executemany(
                    """INSERT OR IGNORE INTO listing_memory
                         (key, source, first_observed, last_observed, expires, last_decision,
                          rejected, material, delivery_identity, processed_at, processed_fp,
                          pending_episode, episode_claim, active_episode, episode_number,
                          revision_number)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", pending_rows)
            copied += len(pending_rows)
            pending_rows.clear()
            _time.sleep(pause_s)          # one core: let the pipeline breathe between batches

        for doc in source_listings.find({}, projection, batch_size=batch):
            key = doc.get("source_listing_key")
            last = doc.get("last_observed_at")
            if not key or not isinstance(last, datetime):
                continue
            last_ms = _ms(last)
            processed_at = doc.get("last_processed_at")
            processed = isinstance(processed_at, datetime)
            expires = last_ms + (processed_ttl if processed else unprocessed_ttl)
            if expires <= now_ms:
                continue
            first = doc.get("first_observed_at")
            decision = doc.get("last_decision")
            pending_rows.append((
                _blob(key), doc.get("source"),
                _ms(first) if isinstance(first, datetime) else last_ms, last_ms, expires,
                decision, int(decision in TERMINAL_DECISIONS and not processed),
                _material(doc) if processed else None,
                _stored_identity(key, doc.get("delivery_identity")),
                _ms(processed_at) if processed else None,
                _blob(doc.get("last_processing_fingerprint")),
                doc.get("pending_episode_id"), doc.get("episode_transition_claim_id"),
                doc.get("active_episode_id"), int(doc.get("episode_number") or 1),
                int(doc.get("revision_number") or 0),
            ))
            if len(pending_rows) >= batch:
                flush()
        flush()

        # The old delivery clock, only for rows keyed like listings (64-hex). Legacy 32-char
        # dedup keys belong to the fuzzy company+title design retired on 2026-09-20; nothing
        # reaches the ledger with such a key any more.
        clocks = []
        for doc in seen_jobs.find({"last_delivery_eligible_at": {"$ne": None}},
                                  {"_id": 1, "last_delivery_eligible_at": 1},
                                  batch_size=batch):
            key, at = str(doc.get("_id") or ""), doc.get("last_delivery_eligible_at")
            if len(key) != 64 or not isinstance(at, datetime):
                continue
            clocks.append((_blob(key), _ms(at)))
        for offset in range(0, len(clocks), batch):
            with self._lock, self._txn():
                for key, at_ms in clocks[offset:offset + batch]:
                    self._conn.execute(
                        """INSERT INTO listing_memory
                             (key, first_observed, last_observed, expires, delivery_eligible_at)
                           VALUES (:key, :at, :at, :expires, :at)
                           ON CONFLICT(key) DO UPDATE SET delivery_eligible_at =
                             MAX(COALESCE(delivery_eligible_at, 0), :at)""",
                        {"key": key, "at": at_ms, "expires": at_ms + processed_ttl})
            _time.sleep(pause_s)
        self.set_meta("mongo_import_done", datetime.now(timezone.utc).isoformat())
        logger.info("Listing memory imported from Mongo", extra={
            "event": "listing_memory_import_complete", "service": "ListingMemory",
            "listings": copied, "delivery_clocks": len(clocks)})
        return copied


class _Transaction:
    """BEGIN IMMEDIATE ... COMMIT/ROLLBACK on an autocommit connection. Reentrant-safe: a nested
    use inside an open transaction is a no-op, so helpers can be composed."""

    def __init__(self, conn):
        self.conn = conn
        self.owner = False

    def __enter__(self):
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
            self.owner = True
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if not self.owner:
            return False
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False
