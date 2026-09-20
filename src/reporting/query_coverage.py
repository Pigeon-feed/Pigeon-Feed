"""Compare a source-native discovery path with explicit residual queries.

This module is deliberately pure.  It knows nothing about Mongo, the listing registry, the
pipeline, or delivery.  The manual coverage harness feeds it rows already returned by source
fetchers and it produces a JSON-serialisable measurement.

Retrieval queries are provenance, never labels.  Role coverage is therefore reported only when
the returned job already carries a reviewed ``canonical_role_id``/``role_family_id``.
"""
from collections import Counter
from typing import Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_TRACKING_KEYS = {
    "ref", "refid", "trk", "trackingid", "utm_campaign", "utm_content", "utm_medium",
    "utm_source", "utm_term",
}


def _normal_url(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query)
                                 if k.lower() not in _TRACKING_KEYS))
        path = parts.path.rstrip("/") or "/"
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))
    except Exception:
        return raw


def stable_discovery_key(job: Mapping) -> str:
    """Stable same-platform identity used by the comparator.

    A source-provided URL hash wins, then its ID, then a normalised URL.  We intentionally do
    not fuzzy-match title/company here: a coverage decision should not be driven by a heuristic
    that can merge two genuinely different openings.
    """
    for field in ("url_hash", "id", "_id"):
        value = str(job.get(field) or "").strip()
        if value:
            return f"{field}:{value}"
    url = _normal_url(job.get("url") or job.get("job_url"))
    return f"url:{url}" if url else ""


def _index(rows: Iterable[Mapping]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for raw in rows:
        row = dict(raw)
        key = stable_discovery_key(row)
        if key and key not in out:
            out[key] = row
    return out


def _role_counts(rows: Iterable[Mapping]) -> dict[str, int]:
    counts = Counter()
    for row in rows:
        role = row.get("canonical_role_id") or row.get("role_family_id")
        counts[str(role) if role else "unassigned"] += 1
    return dict(sorted(counts.items()))


def _examples(index: Mapping[str, Mapping], keys: set[str], limit: int = 12) -> list[dict]:
    rows = []
    for key in sorted(keys):
        row = index[key]
        rows.append({"key": key, "title": str(row.get("title") or ""),
                     "company": str(row.get("company") or ""),
                     "url": str(row.get("url") or row.get("job_url") or "")})
        if len(rows) >= limit:
            break
    return rows


def compare_discovery_paths(backbone_rows: Iterable[Mapping],
                            residual_runs: Sequence[Mapping], *,
                            source: str, window_hours: int,
                            backbone_meta: Mapping | None = None) -> dict:
    """Return overlap and marginal-yield evidence for one source and one time window.

    ``residual_runs`` must already be in the order operators want evaluated.  For the initial
    rollout that is the established tech vocabulary.  ``marginal_unique`` is order-dependent
    by design and says what each additional request family contributes beyond the backbone and
    all earlier residual queries.
    """
    backbone = _index(backbone_rows)
    residual_union: dict[str, dict] = {}
    claimed = set(backbone)
    runs = []
    total_requests = int((backbone_meta or {}).get("requests")
                         or (backbone_meta or {}).get("pages") or 0)

    for raw_run in residual_runs:
        rows = _index(raw_run.get("rows") or ())
        keys = set(rows)
        marginal = keys - claimed
        meta = dict(raw_run.get("meta") or {})
        requests = int(meta.get("requests") or meta.get("pages") or 0)
        total_requests += requests
        runs.append({
            "query": str(raw_run.get("query") or ""),
            "rows_seen": int(meta.get("rows_seen") or len(rows)),
            "unique_jobs": len(keys),
            "overlap_with_backbone": len(keys & set(backbone)),
            "marginal_unique": len(marginal),
            "marginal_per_request": round(len(marginal) / requests, 4) if requests else None,
            "requests": requests,
            "verdict": str(meta.get("verdict") or "unknown"),
            "failover": bool(meta.get("failover", False)),
        })
        for key, row in rows.items():
            residual_union.setdefault(key, row)
        claimed.update(keys)

    broad_keys, residual_keys = set(backbone), set(residual_union)
    union_keys = broad_keys | residual_keys
    overlap = broad_keys & residual_keys
    broad_only = broad_keys - residual_keys
    residual_only = residual_keys - broad_keys
    union_rows = {**residual_union, **backbone}
    healthy = {"ok", "empty"}
    backbone_verdict = str((backbone_meta or {}).get("verdict") or "unknown")
    invalid = []
    if backbone_verdict not in healthy:
        invalid.append(f"backbone:{backbone_verdict}")
    invalid.extend(f"residual:{run['query']}:{run['verdict']}" for run in runs
                   if run["verdict"] not in healthy)
    invalid.extend(f"residual:{run['query']}:failover" for run in runs if run["failover"])
    return {
        "schema_version": "discovery-coverage-comparator/v1",
        "delivery_disabled": True,
        "source": source,
        "window_hours": int(window_hours),
        "measurement_valid": not invalid,
        "invalid_reasons": invalid,
        "totals": {
            "backbone_unique": len(broad_keys),
            "residual_unique": len(residual_keys),
            "union_unique": len(union_keys),
            "overlap": len(overlap),
            "backbone_only": len(broad_only),
            "residual_only": len(residual_only),
            "backbone_union_coverage": round(len(broad_keys) / len(union_keys), 4)
            if union_keys else 0.0,
            "backbone_capture_of_residual": round(len(overlap) / len(residual_keys), 4)
            if residual_keys else None,
            "residual_gap_rate": round(len(residual_only) / len(residual_keys), 4)
            if residual_keys else None,
            "requests": total_requests,
        },
        "backbone": dict(backbone_meta or {}),
        "residual_runs": runs,
        "role_families": _role_counts(union_rows.values()),
        "examples": {
            "backbone_only": _examples(backbone, broad_only),
            "residual_only": _examples(residual_union, residual_only),
        },
        "notes": [
            "delivery, Mongo writes, and listing-registry writes are outside this comparator",
            "retrieval query text is provenance and is never interpreted as a job role",
            "residual marginal yield depends on the displayed query order",
        ],
    }
