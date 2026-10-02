"""Pure helpers for delivery-disabled Workday catalog validation.

The production catalog may contain case-variant rows for one Workday endpoint.  The real adapter
collapses those variants only when they appear in the same tick, so a validation sweep must keep
each endpoint group together while retaining every catalog row for polling-state accounting.
"""

from collections.abc import Iterable, Mapping


def endpoint_key(row: Mapping) -> tuple[str, str, str]:
    """Return the adapter's case-insensitive Workday endpoint identity."""
    return tuple(str(row.get(k) or "").strip().lower() for k in ("host", "tenant", "site"))


def normalize_catalog_rows(docs: Iterable[Mapping]) -> list[dict]:
    """Convert projected Mongo documents to safe local-registry seed rows.

    Invalid rows fail closed instead of reaching the fetcher with an empty endpoint.  No polling
    state or credential is copied from production.
    """
    rows = []
    seen_ids = set()
    for doc in docs:
        board_id = str(doc.get("_id") or "").strip()
        row = {
            "id": board_id,
            "host": str(doc.get("host") or "").strip(),
            "tenant": str(doc.get("tenant") or "").strip(),
            "site": str(doc.get("site") or "").strip(),
            "company_name": str(doc.get("company_name") or "").strip(),
            "has_india": bool(doc.get("has_india")),
        }
        if not board_id or not all(row[k] for k in ("host", "tenant", "site")):
            raise ValueError(f"invalid Workday catalog row: {board_id or '<missing id>'}")
        if board_id in seen_ids:
            raise ValueError(f"duplicate Workday board id: {board_id}")
        seen_ids.add(board_id)
        rows.append(row)
    return sorted(rows, key=lambda r: r["id"].lower())


def endpoint_batches(rows: Iterable[Mapping], batch_size: int) -> list[list[dict]]:
    """Pack complete endpoint groups into batches no larger than ``batch_size``."""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    groups = {}
    for row in rows:
        groups.setdefault(endpoint_key(row), []).append(dict(row))

    batches, current = [], []
    for key in sorted(groups):
        group = sorted(groups[key], key=lambda r: str(r.get("id") or "").lower())
        if len(group) > batch_size:
            raise ValueError(f"one Workday endpoint has {len(group)} rows; batch size is {batch_size}")
        if current and len(current) + len(group) > batch_size:
            batches.append(current)
            current = []
        current.extend(group)
    if current:
        batches.append(current)
    return batches
