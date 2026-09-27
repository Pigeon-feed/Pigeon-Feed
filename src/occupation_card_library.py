"""Permanent, fail-open SQLite occupation-card library owned by the feed host."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Mapping

from src.config import Config, logger
from src.pipeline.occupation_library_contract import (
    LIBRARY_NAMESPACE, build_envelope, card_hash, library_keys, validate_card,
)


SCHEMA_VERSION = 1


class OccupationCardLibrary:
    """One writer plus bounded readers; lookup failure never blocks feed delivery."""

    def __init__(self, path: str | os.PathLike, *, lru_size=512, busy_timeout_ms=250):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lru_size = max(1, int(lru_size))
        self.busy_timeout_ms = max(1, int(busy_timeout_ms))
        self._lru = OrderedDict()
        self._lock = threading.RLock()
        self._migrate()

    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=self.busy_timeout_ms / 1000)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-2048")
        return conn

    def _migrate(self):
        with self._lock, closing(self._connect()) as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS cards(
              card_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, card_json TEXT NOT NULL,
              card_hash TEXT NOT NULL, schema_version TEXT NOT NULL,
              policy_hash TEXT NOT NULL, evidence_version TEXT NOT NULL,
              canonicalizer_version TEXT NOT NULL, provider TEXT, model TEXT,
              created_at INTEGER NOT NULL, validated_at INTEGER NOT NULL,
              state TEXT NOT NULL DEFAULT 'active', correction_reason TEXT,
              replacement_id TEXT);
            CREATE TABLE IF NOT EXISTS variants(
              library_key TEXT PRIMARY KEY, namespace TEXT NOT NULL,
              structural_key TEXT NOT NULL, canonical_title_hash TEXT NOT NULL,
              canonical_evidence_hash TEXT NOT NULL,
              evidence_units_multiset_hash TEXT NOT NULL, card_id TEXT NOT NULL,
              verification_method TEXT NOT NULL, source TEXT, first_seen INTEGER NOT NULL,
              last_seen INTEGER NOT NULL, hit_count INTEGER NOT NULL DEFAULT 0,
              conflict_state TEXT NOT NULL DEFAULT 'none',
              FOREIGN KEY(card_id) REFERENCES cards(card_id));
            CREATE UNIQUE INDEX IF NOT EXISTS variants_structural_active
              ON variants(namespace, structural_key) WHERE conflict_state='none';
            CREATE INDEX IF NOT EXISTS variants_title_hash
              ON variants(namespace, canonical_title_hash);
            CREATE TABLE IF NOT EXISTS alias_edges(
              edge_id INTEGER PRIMARY KEY AUTOINCREMENT, source_key TEXT NOT NULL,
              candidate_key TEXT NOT NULL, result TEXT NOT NULL, features_json TEXT,
              verification_source TEXT NOT NULL, created_at INTEGER NOT NULL,
              UNIQUE(source_key,candidate_key,verification_source));
            CREATE TABLE IF NOT EXISTS conflicts(
              conflict_id INTEGER PRIMARY KEY AUTOINCREMENT, namespace TEXT NOT NULL,
              library_key TEXT NOT NULL, existing_card_hash TEXT NOT NULL,
              incoming_card_hash TEXT NOT NULL, reason TEXT NOT NULL,
              created_at INTEGER NOT NULL, UNIQUE(library_key,incoming_card_hash));
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL,
              updated_at INTEGER NOT NULL);
            """)
            now = int(time.time())
            conn.execute("INSERT OR REPLACE INTO metadata(key,value,updated_at) VALUES(?,?,?)",
                         ("schema_version", str(SCHEMA_VERSION), now))
            conn.commit()

    def lookup(self, row: Mapping) -> dict | None:
        keys = library_keys(row)
        lru_key = (keys["library_key"], keys["structural_key"])
        with self._lock:
            cached = self._lru.get(lru_key)
            if cached is not None:
                self._lru.move_to_end(lru_key)
                return dict(cached)
        try:
            with closing(self._connect()) as conn:
                found = conn.execute(
                    "SELECT v.library_key,v.structural_key,v.card_id,c.card_json,c.card_hash "
                    "FROM variants v JOIN cards c ON c.card_id=v.card_id "
                    "WHERE v.namespace=? AND v.library_key=? AND v.conflict_state='none' "
                    "AND c.state='active'",
                    (LIBRARY_NAMESPACE, keys["library_key"]),
                ).fetchone()
                resolution = "canonical_exact"
                if found is None:
                    found = conn.execute(
                        "SELECT v.library_key,v.structural_key,v.card_id,c.card_json,c.card_hash "
                        "FROM variants v JOIN cards c ON c.card_id=v.card_id "
                        "WHERE v.namespace=? AND v.structural_key=? AND v.conflict_state='none' "
                        "AND c.state='active'",
                        (LIBRARY_NAMESPACE, keys["structural_key"]),
                    ).fetchone()
                    resolution = "structural_exact"
                if found is None:
                    return None
                card = validate_card(json.loads(found["card_json"]))
                if card_hash(card) != found["card_hash"]:
                    raise ValueError("occupation library row failed card hash validation")
                envelope = build_envelope(
                    row, card, card_id=found["card_id"], library_id=found["library_key"],
                    resolution=resolution,
                )
                conn.execute("UPDATE variants SET hit_count=hit_count+1,last_seen=? "
                             "WHERE library_key=?", (int(time.time()), found["library_key"]))
                conn.commit()
        except Exception:
            logger.exception("Occupation-card library lookup failed open", extra={
                "event": "occupation_library_lookup_failed", "service": "Delivery"})
            return None
        with self._lock:
            self._lru[lru_key] = dict(envelope)
            self._lru.move_to_end(lru_key)
            while len(self._lru) > self.lru_size:
                self._lru.popitem(last=False)
        return envelope

    def import_rows(self, rows: list[Mapping]) -> dict:
        outcome = {"same": [], "inserted": [], "conflict": [], "invalid": []}
        if not rows:
            return outcome
        now = int(time.time())
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in rows:
                row_id = str(row.get("_id") or "")
                try:
                    card = validate_card(row.get("card") or {})
                    incoming_hash = card_hash(card)
                    if incoming_hash != str(row.get("card_hash") or ""):
                        raise ValueError("card hash mismatch")
                    required = library_keys(row.get("input_snapshot") or row)
                    for key, expected in required.items():
                        if str(row.get(key) or "") != str(expected):
                            raise ValueError(f"{key} mismatch")
                    existing = conn.execute(
                        "SELECT c.card_hash FROM variants v JOIN cards c ON c.card_id=v.card_id "
                        "WHERE v.library_key=? OR (v.namespace=? AND v.structural_key=?)",
                        (required["library_key"], LIBRARY_NAMESPACE, required["structural_key"]),
                    ).fetchone()
                    if existing is not None and existing["card_hash"] != incoming_hash:
                        conn.execute(
                            "INSERT OR IGNORE INTO conflicts(namespace,library_key,existing_card_hash,"
                            "incoming_card_hash,reason,created_at) VALUES(?,?,?,?,?,?)",
                            (LIBRARY_NAMESPACE, required["library_key"], existing["card_hash"],
                             incoming_hash, "authoritative_key_hash_conflict", now),
                        )
                        outcome["conflict"].append(row_id)
                        continue
                    card_id = incoming_hash
                    conn.execute(
                        "INSERT OR IGNORE INTO cards(card_id,namespace,card_json,card_hash,"
                        "schema_version,policy_hash,evidence_version,canonicalizer_version,provider,"
                        "model,created_at,validated_at,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (card_id, LIBRARY_NAMESPACE,
                         json.dumps(card, ensure_ascii=False, sort_keys=True), incoming_hash,
                         required["card_schema_version"], required["card_policy_sha256"],
                         required["role_evidence_version"], required["canonicalizer_version"],
                         str(row.get("provider") or ""), str(row.get("model") or ""), now, now,
                         "active"),
                    )
                    changed = conn.execute(
                        "INSERT OR IGNORE INTO variants(library_key,namespace,structural_key,"
                        "canonical_title_hash,canonical_evidence_hash,evidence_units_multiset_hash,"
                        "card_id,verification_method,source,first_seen,last_seen) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (required["library_key"], LIBRARY_NAMESPACE, required["structural_key"],
                         required["canonical_title_hash"], required["canonical_evidence_hash"],
                         required["evidence_units_multiset_hash"], card_id, "groq",
                         str(row.get("source") or ""), now, now),
                    ).rowcount
                    outcome["inserted" if changed else "same"].append(row_id)
                except Exception:
                    outcome["invalid"].append(row_id)
            conn.execute("INSERT OR REPLACE INTO metadata(key,value,updated_at) VALUES(?,?,?)",
                         ("last_successful_mongo_sync", str(now), now))
            conn.commit()
        return outcome

    def integrity_check(self) -> bool:
        with closing(self._connect()) as conn:
            return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    def quarantine(self, library_key: str, *, reason: str) -> bool:
        """Disable a reviewed bad card and every structural alias that can resolve to it."""
        now = int(time.time())
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            found = conn.execute(
                "SELECT card_id FROM variants WHERE library_key=?", (str(library_key),)
            ).fetchone()
            if found is None:
                conn.rollback()
                return False
            conn.execute(
                "UPDATE cards SET state='quarantined',correction_reason=? WHERE card_id=?",
                (str(reason)[:1000], found["card_id"]),
            )
            conn.execute("INSERT OR REPLACE INTO metadata(key,value,updated_at) VALUES(?,?,?)",
                         ("last_quarantine", str(library_key), now))
            conn.commit()
            self._lru.clear()
            return True

    def supersede(self, library_key: str, card: Mapping, *, reason: str,
                  provider="reviewed", model="human-review") -> str:
        """Atomically archive one active answer and activate a reviewed replacement."""
        replacement = validate_card(card)
        replacement_hash = card_hash(replacement)
        now = int(time.time())
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            found = conn.execute(
                "SELECT v.card_id,c.namespace,c.schema_version,c.policy_hash,"
                "c.evidence_version,c.canonicalizer_version FROM variants v "
                "JOIN cards c ON c.card_id=v.card_id WHERE v.library_key=?",
                (str(library_key),),
            ).fetchone()
            if found is None:
                conn.rollback()
                raise KeyError("occupation-card library key does not exist")
            conn.execute(
                "INSERT OR IGNORE INTO cards(card_id,namespace,card_json,card_hash,"
                "schema_version,policy_hash,evidence_version,canonicalizer_version,provider,"
                "model,created_at,validated_at,state,correction_reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (replacement_hash, found["namespace"],
                 json.dumps(replacement, ensure_ascii=False, sort_keys=True), replacement_hash,
                 found["schema_version"], found["policy_hash"], found["evidence_version"],
                 found["canonicalizer_version"], str(provider), str(model), now, now, "active",
                 str(reason)[:1000]),
            )
            conn.execute(
                "UPDATE cards SET state='superseded',correction_reason=?,replacement_id=? "
                "WHERE card_id=?",
                (str(reason)[:1000], replacement_hash, found["card_id"]),
            )
            # All exact variants sharing the old structural answer move together. This keeps the
            # unique structural authority coherent instead of serving old/new cards by ordering.
            conn.execute("UPDATE variants SET card_id=? WHERE card_id=?",
                         (replacement_hash, found["card_id"]))
            conn.execute("INSERT OR REPLACE INTO metadata(key,value,updated_at) VALUES(?,?,?)",
                         ("last_supersede", str(library_key), now))
            conn.commit()
            self._lru.clear()
            return replacement_hash

    def backup(self, destination: str | os.PathLike):
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, closing(self._connect()) as conn:
            now = int(time.time())
            conn.execute("INSERT OR REPLACE INTO metadata(key,value,updated_at) VALUES(?,?,?)",
                         ("last_backup", str(target), now))
            conn.commit()
        with self._lock, closing(self._connect()) as conn:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        with self._lock, closing(self._connect()) as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)

    def restore(self, source: str | os.PathLike):
        """Restore a known-good SQLite backup through SQLite's consistent backup API."""
        backup = Path(source)
        if not backup.is_file():
            raise FileNotFoundError(str(backup))
        with self._lock, closing(sqlite3.connect(str(backup))) as origin, \
                closing(self._connect()) as destination:
            if origin.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("occupation_card_library_backup_integrity_failed")
            origin.backup(destination)
            self._lru.clear()


_LIBRARY = None
_LIBRARY_LOCK = threading.Lock()


def get_library() -> OccupationCardLibrary:
    global _LIBRARY
    if _LIBRARY is None:
        with _LIBRARY_LOCK:
            if _LIBRARY is None:
                _LIBRARY = OccupationCardLibrary(Config.OCCUPATION_CARD_LIBRARY_PATH)
    return _LIBRARY


def lookup_envelope(row: Mapping) -> dict | None:
    try:
        return get_library().lookup(row)
    except Exception:
        logger.exception("Occupation-card library unavailable; sending ordinary payload", extra={
            "event": "occupation_library_unavailable", "service": "Delivery"})
        return None


def sync_pending_from_mongo(limit=64) -> bool:
    """Import one bounded Mongo bridge unit; SQLite commit always precedes acknowledgement."""
    from src.database.db import Database
    db = Database()
    collection = db.db["matcher_occupation_cards"]
    rows = list(collection.find({
        "status": "done", "library_sync.status": "pending",
    }).sort([("created_at", 1), ("_id", 1)]).limit(max(1, min(64, int(limit)))))
    if not rows:
        return True
    outcome = get_library().import_rows(rows)
    now = datetime.now(timezone.utc)
    for state in ("inserted", "same"):
        ids = outcome[state]
        if ids:
            collection.update_many({"_id": {"$in": ids}}, {"$set": {
                "library_sync.status": "acknowledged", "library_sync.acknowledged_at": now,
                "expires_at": now + timedelta(days=14),
            }})
    if outcome["conflict"]:
        collection.update_many({"_id": {"$in": outcome["conflict"]}}, {"$set": {
            "library_sync.status": "conflict", "library_sync.conflict_at": now,
        }, "$unset": {"expires_at": ""}})
    if outcome["invalid"]:
        collection.update_many({"_id": {"$in": outcome["invalid"]}}, {"$set": {
            "library_sync.status": "invalid", "library_sync.invalid_at": now,
        }, "$unset": {"expires_at": ""}})
    return True


def verify_and_backup() -> bool:
    library = get_library()
    if not library.integrity_check():
        raise RuntimeError("occupation_card_library_integrity_failed")
    free_mb = shutil.disk_usage(library.path.parent).free / (1024 * 1024)
    if free_mb < int(Config.OCCUPATION_CARD_LIBRARY_MIN_FREE_MB):
        try:
            from src.notifier.admin_alerts import BotApiClient
            BotApiClient().send_api_critical_alert(
                "Occupation-card library storage low",
                f"Only {free_mb:.0f} MiB remain beside {library.path.name}.",
                "Expand or archive the persistent OCI volume before writes fail.",
            )
        finally:
            raise RuntimeError("occupation_card_library_free_space_low")
    library.backup(Config.OCCUPATION_CARD_LIBRARY_BACKUP_PATH)
    try:
        from src import metrics
        metrics.occupation_library_bytes.set(library.path.stat().st_size)
        metrics.occupation_library_last_backup.set(time.time())
    except Exception:
        pass            # telemetry must never fail the maintenance job
    return True
