"""Small last-known-good source taxonomy snapshots in the named SQLite registry."""
import hashlib
import json
import time

from src.registry import db as rdb


def load(name):
    with rdb._lock:
        row = rdb.connect().execute(
            "SELECT value FROM registry_meta WHERE key=?", (f"source_catalog:{name}",)
        ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def candidate(name, values, *, minimum, version, now=None):
    """Build and validate a catalog snapshot without changing the registry."""
    values = sorted({str(value).strip() for value in values if str(value).strip()})
    if len(values) < int(minimum):
        raise ValueError(f"{name}: truncated catalog ({len(values)} < {minimum})")
    fingerprint = hashlib.sha256("\n".join(values).encode()).hexdigest()
    return {"name": name, "version": str(version), "fingerprint": fingerprint,
            "count": len(values), "values": values,
            "updated_at": int(now if now is not None else time.time())}


def encode(payload):
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def adopt(name, values, *, minimum, version, now=None):
    payload = candidate(name, values, minimum=minimum, version=version, now=now)
    with rdb._lock:
        conn = rdb.connect()
        conn.execute(
            "INSERT INTO registry_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"source_catalog:{name}", encode(payload)),
        )
        conn.commit()
    return payload


def load_attempt(name):
    """Return bounded metadata for the last catalog attempt, independently of the LKG."""
    with rdb._lock:
        row = rdb.connect().execute(
            "SELECT value FROM registry_meta WHERE key=?",
            (f"source_catalog_attempt:{name}",),
        ).fetchone()
    if not row:
        return None
    try:
        value = json.loads(row[0])
        return value if isinstance(value, dict) else None
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def note_attempt(name, *, outcome, reason="none", diagnostics=None, now=None):
    """Persist one low-cardinality attempt record without changing the accepted catalog."""
    diagnostics = diagnostics or {}
    payload = {
        "name": str(name), "attempted_at": int(now if now is not None else time.time()),
        "outcome": str(outcome)[:32], "reason": str(reason)[:64],
        "status": int(diagnostics.get("status") or 0),
        "final_host": str(diagnostics.get("final_host") or "")[:120],
        "final_path": str(diagnostics.get("final_path") or "")[:240],
        "content_type": str(diagnostics.get("content_type") or "")[:120],
        "body_bytes": max(0, int(diagnostics.get("body_bytes") or 0)),
        "has_next_data": bool(diagnostics.get("has_next_data")),
        "generic_path_count": max(0, int(diagnostics.get("generic_path_count") or 0)),
        "legacy_path_count": max(0, int(diagnostics.get("legacy_path_count") or 0)),
        "accepted_unique_count": max(0, int(diagnostics.get("accepted_unique_count") or 0)),
        "response_fingerprint": str(diagnostics.get("response_fingerprint") or "")[:64],
    }
    with rdb._lock:
        conn = rdb.connect()
        conn.execute(
            "INSERT INTO registry_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"source_catalog_attempt:{name}", encode(payload)),
        )
        conn.commit()
    return payload


def wellfound_page_count():
    """Last accepted broad-ring size; one transient lower report cannot shrink it."""
    state = load("wellfound_broad_pages") or {}
    return int(state.get("known") or 0)


def note_wellfound_complete_page_count(reported, *, now=None, shrink_confirmations=2):
    reported = max(0, int(reported or 0))
    if not reported:
        return load("wellfound_broad_pages") or {}
    prior = load("wellfound_broad_pages") or {}
    known = int(prior.get("known") or 0)
    candidate = int(prior.get("shrink_candidate") or 0)
    confirmations = int(prior.get("shrink_confirmations") or 0)
    if not known or reported >= known:
        known, candidate, confirmations = reported, 0, 0
    elif reported == candidate:
        confirmations += 1
        if confirmations >= int(shrink_confirmations):
            known, candidate, confirmations = reported, 0, 0
    else:
        candidate, confirmations = reported, 1
    payload = {"known": known, "shrink_candidate": candidate,
               "shrink_confirmations": confirmations,
               "updated_at": int(now if now is not None else time.time())}
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    with rdb._lock:
        conn = rdb.connect()
        conn.execute(
            "INSERT INTO registry_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("source_catalog:wellfound_broad_pages", encoded),
        )
        conn.commit()
    return payload
