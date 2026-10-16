"""Discover ATS boards from URLScan browser-network observations.

Search results identify scans which contacted an ATS.  The result JSON is then inspected for the
actual request URLs, which recovers embedded boards that ordinary page/URL crawls miss.  Runs are
bounded, checkpointed in SQLite, and exported to a CSV for ``board_inventory.py ingest``.

URLScan asks bulk users to use an API key, honor 429/backoff, restrict searches by date, and avoid
mirroring its database.  This tool follows those constraints and requires ``--execute``.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from board_url_extract import extract_findings


SEARCH_API = "https://urlscan.io/api/v1/search/"
RESULT_API = "https://urlscan.io/api/v1/result/{uuid}/"
UA = "PigeonFeed-board-discovery/1.0 (+https://github.com/Pigeon-feed/Pigeon-Feed)"
DEFAULT_QUERIES = (
    "domain:boards.greenhouse.io", "domain:boards-api.greenhouse.io",
    "domain:jobs.lever.co", "domain:jobs.ashbyhq.com", "domain:api.ashbyhq.com",
    "domain:careers.smartrecruiters.com", "domain:api.smartrecruiters.com",
    "domain:apply.workable.com", "domain:breezy.hr", "domain:myworkdayjobs.com",
    "domain:icims.com", "domain:hire.trakstar.com", "domain:recruit.hirebridge.com",
    "domain:taleo.net", "domain:oraclecloud.com", "domain:recruitee.com",
    "domain:teamtailor.com", "domain:ats.rippling.com",
)


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _request_json(url: str, api_key: str, *, timeout=45, retries=5):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if api_key:
        headers["api-key"] = api_key
    last = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read(25_000_000))
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code != 429:
                raise
            retry_after = exc.headers.get("Retry-After")
            delay = float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt
            time.sleep(min(60, max(1, delay)))
        except (TimeoutError, urllib.error.URLError) as exc:
            last = exc
            time.sleep(min(30, 2 ** attempt))
    raise RuntimeError(f"URLScan request failed: {type(last).__name__}: {last}")


def _open_state(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(path)
    cx.execute("""CREATE TABLE IF NOT EXISTS scans (
        uuid TEXT PRIMARY KEY, query TEXT NOT NULL, page_url TEXT,
        status TEXT NOT NULL, checked_at TEXT NOT NULL, error TEXT)""")
    cx.execute("""CREATE TABLE IF NOT EXISTS findings (
        uuid TEXT NOT NULL, canonical_url TEXT NOT NULL, ats_platform TEXT NOT NULL,
        evidence_url TEXT NOT NULL, fingerprint TEXT NOT NULL, source_context TEXT,
        PRIMARY KEY (uuid, canonical_url, evidence_url))""")
    return cx


def _search(query: str, api_key: str, *, size: int, search_after: str = ""):
    params = {"q": query, "size": str(size)}
    if search_after:
        params["search_after"] = search_after
    return _request_json(SEARCH_API + "?" + urllib.parse.urlencode(params), api_key)


def _page_url(result: dict) -> str:
    return str((result.get("page") or {}).get("url") or
               (result.get("task") or {}).get("url") or "")


def _write_output(cx, output: Path):
    output.parent.mkdir(parents=True, exist_ok=True)
    rows = cx.execute("""SELECT canonical_url, ats_platform, evidence_url, fingerprint,
                                source_context
                         FROM findings
                         ORDER BY ats_platform, canonical_url, evidence_url""")
    with output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(("canonical_url", "ats_platform", "evidence_url", "fingerprint",
                         "source_context"))
        writer.writerows(rows)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--checkpoint", type=Path, default=Path("data/urlscan_discovery.db"))
    ap.add_argument("--query", action="append",
                    help="URLScan search query; repeat it. Defaults to known ATS domains")
    ap.add_argument("--days", type=int, default=365,
                    help="add a recent-date restriction to every query")
    ap.add_argument("--max-scans-per-query", type=int, default=100)
    ap.add_argument("--page-size", type=int, default=100)
    ap.add_argument("--api-key-env", default="URLSCAN_API_KEY")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--execute", action="store_true",
                    help="required safety latch: use URLScan's public API")
    args = ap.parse_args(argv)
    if not args.execute:
        raise SystemExit("refusing network access without --execute")
    if args.max_scans_per_query < 1 or args.page_size < 1:
        raise SystemExit("scan and page limits must be positive")
    api_key = os.getenv(args.api_key_env, "")
    queries = args.query or list(DEFAULT_QUERIES)
    cx = _open_state(args.checkpoint)
    processed = new_findings = search_hits = 0
    try:
        for base_query in queries:
            query = f"date:>now-{args.days}d AND ({base_query})" if args.days else base_query
            remaining, after = args.max_scans_per_query, ""
            while remaining > 0:
                page = _search(query, api_key, size=min(args.page_size, remaining),
                               search_after=after)
                results = page.get("results") or []
                if not results:
                    break
                search_hits += len(results)
                for result in results[:remaining]:
                    uuid = str(result.get("_id") or (result.get("task") or {}).get("uuid") or "")
                    if not uuid:
                        continue
                    existing = cx.execute("SELECT status FROM scans WHERE uuid=?", [uuid]).fetchone()
                    if existing and existing[0] == "done":
                        continue
                    if existing and not args.retry_failed:
                        continue
                    page_url = _page_url(result)
                    search_findings = extract_findings(
                        json.dumps(result, ensure_ascii=False), source_url=page_url,
                        source_context=f"urlscan-search:{uuid}")
                    if not api_key:
                        cx.execute("DELETE FROM findings WHERE uuid=?", [uuid])
                        cx.executemany("INSERT OR REPLACE INTO findings VALUES (?,?,?,?,?,?)", [
                            [uuid, row.canonical_url, row.ats_platform, row.evidence_url,
                             row.fingerprint, row.source_context] for row in search_findings])
                        status = "search_only" if search_findings else "failed"
                        cx.execute("INSERT OR REPLACE INTO scans VALUES (?,?,?,?,?,?)",
                                   [uuid, query, page_url, status, utc_now(),
                                    "result_trace_skipped:no_api_key"])
                        cx.commit()
                        new_findings += len(search_findings)
                        processed += 1
                        continue
                    try:
                        payload = _request_json(RESULT_API.format(uuid=uuid), api_key)
                        # JSON serialization exposes request URLs at every nesting level without
                        # binding this tool to URLScan's HAR field layout.
                        result_findings = extract_findings(
                            json.dumps(payload, ensure_ascii=False), source_url=page_url,
                            source_context=f"urlscan-result:{uuid}")
                        findings = search_findings + result_findings
                        cx.execute("DELETE FROM findings WHERE uuid=?", [uuid])
                        cx.executemany("INSERT OR REPLACE INTO findings VALUES (?,?,?,?,?,?)", [
                            [uuid, row.canonical_url, row.ats_platform, row.evidence_url,
                             row.fingerprint, row.source_context] for row in findings])
                        cx.execute("INSERT OR REPLACE INTO scans VALUES (?,?,?,?,?,NULL)",
                                   [uuid, query, page_url, "done", utc_now()])
                        new_findings += len(findings)
                    except Exception as exc:
                        cx.execute("DELETE FROM findings WHERE uuid=?", [uuid])
                        cx.executemany("INSERT OR REPLACE INTO findings VALUES (?,?,?,?,?,?)", [
                            [uuid, row.canonical_url, row.ats_platform, row.evidence_url,
                             row.fingerprint, row.source_context] for row in search_findings])
                        status = "search_only" if search_findings else "failed"
                        cx.execute("INSERT OR REPLACE INTO scans VALUES (?,?,?,?,?,?)",
                                   [uuid, query, page_url, status, utc_now(),
                                    f"{type(exc).__name__}: {exc}"[:500]])
                        new_findings += len(search_findings)
                    cx.commit()
                    processed += 1
                remaining -= len(results)
                sort = results[-1].get("sort")
                if not page.get("has_more") or not sort:
                    break
                after = ",".join(str(value) for value in sort) if isinstance(sort, list) else str(sort)
                time.sleep(0.5)
            print(f"[{base_query}] search_hits={args.max_scans_per_query - remaining} "
                  f"processed_total={processed}", flush=True)
    finally:
        _write_output(cx, args.out)
        unique = cx.execute("SELECT count(*) FROM findings").fetchone()[0]
        failures = cx.execute("SELECT count(*) FROM scans WHERE status='failed'").fetchone()[0]
        search_only = cx.execute(
            "SELECT count(*) FROM scans WHERE status='search_only'").fetchone()[0]
        cx.close()
    print(json.dumps({"queries": len(queries), "search_hits": search_hits,
                      "new_result_findings": new_findings, "unique_rows": unique,
                      "processed_scans": processed, "failed_scans": failures,
                      "search_only_scans": search_only,
                      "api_key_present": bool(api_key), "output": str(args.out),
                      "checkpoint": str(args.checkpoint)}, indent=2))


if __name__ == "__main__":
    main()
