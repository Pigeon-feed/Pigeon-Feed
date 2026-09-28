"""Recover public job-duty evidence for an explicit, test-only set of stored jobs.

This operator tool never writes to Mongo and ignores freshness because its output is matcher
research evidence, not a delivery corpus.  It uses the same public source clients/parsers as the
live adapters and records unavailable evidence explicitly instead of fabricating text.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.sources import naukri, niche  # noqa: E402


SCHEMA_VERSION = "matcher-public-job-evidence/2026-09-08-v1"
_TRAILING_ID = re.compile(r"-(\d+)(?:[/?#]|$)")


def _read_corpora(paths) -> dict[str, dict]:
    selected = {}
    for path in paths:
        with Path(path).open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                job_id = str(row.get("_id") or row.get("id") or "")
                if job_id:
                    selected[job_id] = row
    return selected


def _url_source_id(url: str) -> str | None:
    matches = _TRAILING_ID.findall(str(url or ""))
    return matches[-1] if matches else None


def collect_naukri(rows, *, session=None, timeout=30) -> dict[str, dict]:
    session = session or naukri._session()
    get = naukri._default_http(session, timeout)
    output = {}
    for job_id, row in rows.items():
        source_id = _url_source_id(row.get("job_url") or "")
        if not source_id:
            continue
        try:
            status, body = get(
                naukri.DETAIL_URL.format(source_id), page_key=source_id
            )
            payload = json.loads(body) if status == 200 else {}
            details = payload.get("jobDetails") or {}
            description = details.get("description") or ""
        except Exception:
            status, details, description = None, {}, ""
        output[job_id] = {
            "job_id": job_id,
            "title": row.get("title"),
            "source": row.get("source"),
            "description": naukri._clean(description),
            "job_function": details.get("functionalArea") or details.get("jobRole"),
            "evidence_status": "available" if description else "unavailable",
            "evidence_route": "naukri_public_detail",
            "source_http_status": status,
        }
    return output


def collect_unstop(rows, *, session=None, max_pages=20, per_page=100) -> dict[str, dict]:
    session = session or niche._session()
    targets = {
        source_id: (job_id, row)
        for job_id, row in rows.items()
        for source_id in [_url_source_id(row.get("job_url") or "")]
        if source_id
    }
    found = {}
    for opportunity in ("jobs", "internships"):
        for page in range(1, int(max_pages) + 1):
            items, meta = niche._unstop_page(
                session, opportunity, page, per_page=int(per_page)
            )
            for item in items:
                source_id = str(item.get("id") or "")
                if source_id not in targets:
                    continue
                job_id, row = targets[source_id]
                functions = [
                    str(value.get("name") or "").strip()
                    for value in (item.get("workfunction") or [])
                    if isinstance(value, dict) and value.get("name")
                ]
                found[job_id] = {
                    "job_id": job_id,
                    "title": row.get("title"),
                    "source": row.get("source"),
                    "description": str(item.get("details") or ""),
                    "job_function": ", ".join(functions),
                    "evidence_status": (
                        "available" if item.get("details") else "unavailable"
                    ),
                    "evidence_route": "unstop_public_listing_details",
                    "source_http_status": 200,
                }
            if len(found) == len(targets) or meta.get("exhausted"):
                break
        if len(found) == len(targets):
            break
    for source_id, (job_id, row) in targets.items():
        if job_id not in found:
            found[job_id] = {
                "job_id": job_id,
                "title": row.get("title"),
                "source": row.get("source"),
                "description": "",
                "job_function": None,
                "evidence_status": "unavailable",
                "evidence_route": "unstop_public_listing_details",
                "source_http_status": None,
                "source_id": source_id,
            }
    return found


def collect(corpus_rows, job_ids, *, max_pages=20):
    wanted = {job_id: corpus_rows[job_id] for job_id in job_ids if job_id in corpus_rows}
    by_source = {
        "naukri": {key: row for key, row in wanted.items()
                   if str(row.get("source") or "") == "naukri.com"},
        "unstop": {key: row for key, row in wanted.items()
                   if str(row.get("source") or "") == "unstop.com"},
    }
    output = {}
    output.update(collect_naukri(by_source["naukri"]))
    output.update(collect_unstop(by_source["unstop"], max_pages=max_pages))
    for job_id, row in wanted.items():
        output.setdefault(job_id, {
            "job_id": job_id,
            "title": row.get("title"),
            "source": row.get("source"),
            "description": "",
            "job_function": None,
            "evidence_status": "unavailable",
            "evidence_route": "unsupported_source",
            "source_http_status": None,
        })
    return [output[key] for key in sorted(output)]


def select_reviewed_jobs(corpus_rows, review_paths, *, limit, excluded=()):
    """Choose a deterministic, role-balanced evidence sample from reviewed pairs.

    Only jobs with both a reviewed positive and a reviewed negative pair are useful for the
    architecture comparison. Selection balances positive-role and source coverage; it never
    looks at a model score or manufactures a label.
    """
    by_job = defaultdict(lambda: {"positive_roles": set(), "negative_roles": set()})
    for path in review_paths:
        with Path(path).open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                job_id = str(row.get("job_id") or "")
                role_id = str(row.get("role_id") or "")
                label = str(row.get("label") or "")
                if job_id and role_id and label in {"relevant", "not_relevant"}:
                    key = "positive_roles" if label == "relevant" else "negative_roles"
                    by_job[job_id][key].add(role_id)
    excluded = {str(value) for value in excluded}
    candidates = {
        job_id: labels for job_id, labels in by_job.items()
        if job_id in corpus_rows
        and job_id not in excluded
        and corpus_rows[job_id].get("source") in {"naukri.com", "unstop.com"}
        and labels["positive_roles"] and labels["negative_roles"]
    }
    selected = []
    role_counts = defaultdict(int)
    source_counts = defaultdict(int)
    while candidates and len(selected) < int(limit):
        def priority(item):
            job_id, labels = item
            source = str(corpus_rows[job_id].get("source") or "")
            least_role_coverage = min(role_counts[role] for role in labels["positive_roles"])
            identity = hashlib.sha256(job_id.encode("utf-8")).hexdigest()
            return (least_role_coverage, source_counts[source], identity)

        job_id, labels = min(candidates.items(), key=priority)
        selected.append(job_id)
        source_counts[str(corpus_rows[job_id].get("source") or "")] += 1
        for role in labels["positive_roles"]:
            role_counts[role] += 1
        del candidates[job_id]
    return selected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", type=Path, action="append", required=True)
    parser.add_argument("--job-id", action="append", default=[])
    parser.add_argument("--reviewed-pairs", type=Path, action="append", default=[])
    parser.add_argument("--max-selected-jobs", type=int, default=100)
    parser.add_argument("--exclude-evidence", type=Path, action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-unstop-pages", type=int, default=20)
    args = parser.parse_args()
    corpus = _read_corpora(args.corpus)
    excluded = []
    for path in args.exclude_evidence:
        payload = json.loads(path.read_text(encoding="utf-8"))
        records = payload.get("records") if isinstance(payload, dict) else payload
        excluded.extend(str(row.get("job_id") or "") for row in records)
    selected = list(args.job_id)
    if args.reviewed_pairs:
        selected.extend(select_reviewed_jobs(
            corpus, args.reviewed_pairs, limit=args.max_selected_jobs,
            excluded=set(excluded) | set(selected),
        ))
    selected = list(dict.fromkeys(selected))
    if not selected:
        parser.error("provide --job-id or --reviewed-pairs")
    rows = collect(corpus, selected, max_pages=args.max_unstop_pages)
    report = {
        "schema_version": SCHEMA_VERSION,
        "status": "test_only_public_evidence",
        "requested_jobs": len(selected),
        "jobs_found_in_corpora": sum(job_id in corpus for job_id in selected),
        "available": sum(row["evidence_status"] == "available" for row in rows),
        "unavailable": sum(row["evidence_status"] != "available" for row in rows),
        "records": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n",
                           encoding="utf-8")
    print(json.dumps({key: report[key] for key in (
        "requested_jobs", "jobs_found_in_corpora", "available", "unavailable"
    )}, sort_keys=True))


if __name__ == "__main__":
    main()
