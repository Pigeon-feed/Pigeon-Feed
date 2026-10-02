"""Extract genuinely new job titles between two frozen calibration corpus snapshots."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import unicodedata


SCHEMA_VERSION = "calibration-corpus-diff/2026-09-06-v1"


def _read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _job_id(row) -> str:
    return str(row.get("_id") or row.get("id") or "").strip()


def title_key(value) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"\s+", " ", text).strip()


def new_title_rows(before: list[dict], after: list[dict]) -> tuple[list[dict], dict]:
    before_ids = {_job_id(row) for row in before if _job_id(row)}
    before_titles = {title_key(row.get("title") or row.get("raw_title")) for row in before}
    before_titles.discard("")
    selected, seen_titles = [], set()
    after_only_ids = 0
    skipped_existing_title = 0
    skipped_duplicate_new_title = 0
    for row in after:
        job_id = _job_id(row)
        key = title_key(row.get("title") or row.get("raw_title"))
        if not job_id or job_id in before_ids:
            continue
        after_only_ids += 1
        if not key or key in before_titles:
            skipped_existing_title += 1
            continue
        if key in seen_titles:
            skipped_duplicate_new_title += 1
            continue
        seen_titles.add(key)
        selected.append(dict(row))
    return selected, {
        "after_only_job_ids": after_only_ids,
        "skipped_existing_title": skipped_existing_title,
        "skipped_duplicate_new_title": skipped_duplicate_new_title,
    }


def main(argv=None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--after", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    before_body = args.before.read_bytes()
    after_body = args.after.read_bytes()
    before = _read_jsonl(args.before)
    after = _read_jsonl(args.after)
    if len(after) < len(before):
        raise SystemExit("after snapshot is smaller than before; refusing an ambiguous diff")
    rows, exclusions = new_title_rows(before, after)
    body = "".join(
        json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in rows
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    body_bytes = body.encode("utf-8")
    args.output.write_bytes(body_bytes)
    by_family = Counter(str(row.get("adapter_family") or "unknown") for row in rows)
    by_source = Counter(str(row.get("source") or "unknown") for row in rows)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "before": {
            "path": str(args.before.resolve()),
            "rows": len(before),
            "sha256": hashlib.sha256(before_body).hexdigest(),
        },
        "after": {
            "path": str(args.after.resolve()),
            "rows": len(after),
            "sha256": hashlib.sha256(after_body).hexdigest(),
        },
        "output": {
            "path": str(args.output.resolve()),
            "rows": len(rows),
            "sha256": hashlib.sha256(body_bytes).hexdigest(),
        },
        "identity": "new job id and previously unseen NFKC/casefold/whitespace title",
        "exclusions": exclusions,
        "adapter_families": dict(sorted(by_family.items())),
        "sources": dict(sorted(by_source.items())),
    }
    manifest_path = args.output.with_suffix(args.output.suffix + ".manifest.json")
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps({"manifest": str(manifest_path.resolve()), **manifest}, indent=2))


if __name__ == "__main__":
    main()
