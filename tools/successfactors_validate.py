"""Validate local SAP SuccessFactors candidates without adding a production adapter.

SuccessFactors Career Site Builder has two generations on customer-owned domains.  This bounded,
checkpointed laptop tool recognizes both: classic HTML rows/tiles and the new `unify` JSON search
API.  It records live/empty/rejected/no-verdict evidence as CSV; merge that evidence with:

    python tools/board_inventory.py import-validations data/sf_validation.csv \
        --validator successfactors_validator

No Mongo write exists here.  A live result means the host is a proven SuccessFactors board, not
that the feed has a SuccessFactors production adapter.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from board_inventory import DEFAULT_DB, DEFAULT_SNAPSHOT, _open_inventory


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
SEARCH = "/search/?q=&locationsearch=India&sortColumn=referencedate&sortDirection=desc&startrow=0"
UNSCOPED_SEARCH = "/search/?q=&sortColumn=referencedate&sortDirection=desc&startrow=0"
UNIFY = "/services/recruiting/v1/jobs"


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def classify_classic(body: str):
    rows = len(re.findall(r'<tr class=["\']data-row[^"\']*["\']', body, re.I))
    tiles = len(re.findall(r'<li class=["\'][^"\']*job-tile\b', body, re.I))
    label = re.search(r'<span class=["\'][^"\']*paginationLabel[^"\']*["\'][^>]*>'
                      r'(.*?)</span>', body, re.I | re.S)
    total_match = re.search(r"\bof\s+([\d,]+)", re.sub(r"<[^>]+>", " ",
                                                         label.group(1) if label else ""), re.I)
    # The page-size count is only a lower bound.  Store India supply only when the site's
    # pagination label publishes the exact total; an invented total would corrupt ranking.
    total = int(total_match.group(1).replace(",", "")) if total_match else None
    if rows or tiles:
        return "live", total, "classic_table" if rows else "classic_tiles", 0.98
    lowered = body.lower()
    identity = any(marker in lowered for marker in (
        "jobs2web", "data-csb", "csb-", "successfactors", "rmk"))
    empty_surface = bool(label or re.search(
        r"no (?:results|jobs)|did not match|0 results", lowered))
    if identity and empty_surface:
        return "empty", 0, "classic", 0.85
    return None


def classify_unify(data):
    if not isinstance(data, dict) or not ({"totalJobs", "jobSearchResult"} & set(data)):
        return None
    try:
        total = int(data.get("totalJobs") or 0)
    except (TypeError, ValueError):
        total = len(data.get("jobSearchResult") or [])
    return ("live" if total else "empty", total, "unify", 0.99)


def unify_rows_are_india(data):
    rows = data.get("jobSearchResult") or [] if isinstance(data, dict) else []
    if not rows:
        return False
    for row in rows:
        value = row.get("response") or row
        location = " ".join(str(value.get(key) or "") for key in (
            "jobLocationCountry", "jobLocationShort"))
        if not re.search(r"(?:\bIndia\b|\bIND(?:-|\b))", location, re.I):
            return False
    return True


def _request(url: str, *, timeout: float, data=None):
    headers = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
               "Accept": "application/json" if data is not None else
                         "text/html,application/xhtml+xml,*/*;q=0.8"}
    encoded = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        encoded = json.dumps(data).encode()
    started = time.monotonic()
    try:
        request = urllib.request.Request(url, data=encoded, headers=headers,
                                         method="POST" if data is not None else "GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(3_000_000)
            return response.status, raw, response.geturl(), time.monotonic() - started, ""
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(10_000), exc.geturl(), time.monotonic() - started, ""
    except Exception as exc:
        return None, b"", url, time.monotonic() - started, f"{type(exc).__name__}: {exc}"


def validate(url: str, *, timeout: float):
    host = urlsplit(url).hostname or ""
    checked_at = utc_now()
    status, raw, final_url, elapsed, error = _request(f"https://{host}{SEARCH}", timeout=timeout)
    requests, total_bytes = 1, len(raw)
    details = {"host": host, "final_url": final_url, "seconds": round(elapsed, 3)}
    if status is None:
        details["error"] = error
        return _row(url, "no_verdict", checked_at, None, requests, total_bytes,
                    None, None, 0.0, details)
    body = raw.decode("utf-8", "replace")
    classic = classify_classic(body) if status == 200 else None
    if classic and classic[0] == "live":
        verdict, _page_total, variant, confidence = classic
        # Some themes ignore locationsearch.  Rows prove the board, not India supply.
        return _row(url, verdict, checked_at, status, requests, total_bytes,
                    None, variant, confidence, details)

    lowered = body.lower()
    looks_sf = bool(classic or any(marker in lowered for marker in (
        "unify", "data-csb", "csb-", "successfactors", "jobs2web", "rmk")))
    if status == 200 and looks_sf:
        payload = {"locale": "en_US", "pageNumber": 0, "sortBy": "date", "keywords": "",
                   "location": "India", "facetFilters": {}, "brand": "", "skills": [],
                   "categoryId": 0, "alertId": "", "rcmCandidateId": ""}
        api_status, api_raw, api_final, api_elapsed, api_error = _request(
            f"https://{host}{UNIFY}", timeout=timeout, data=payload)
        requests += 1
        total_bytes += len(api_raw)
        details.update({"api_http_status": api_status, "api_final_url": api_final,
                        "api_seconds": round(api_elapsed, 3)})
        if api_error:
            details["api_error"] = api_error
        if api_status == 200:
            try:
                api_data = json.loads(api_raw)
                unify = classify_unify(api_data)
            except json.JSONDecodeError:
                unify = None
            if unify:
                verdict, india_jobs, variant, confidence = unify
                if verdict == "live":
                    india_jobs = india_jobs if unify_rows_are_india(api_data) else None
                    return _row(url, "live", checked_at, status, requests, total_bytes,
                                india_jobs, variant, confidence, details)
                # A zero India result proves the product, not an empty board.  HCLTech is the
                # measured counterexample: its country lives in custom fields and this filter
                # returns zero despite thousands of jobs.
                unscoped_payload = dict(payload, location="")
                all_status, all_raw, all_final, all_elapsed, all_error = _request(
                    f"https://{host}{UNIFY}", timeout=timeout, data=unscoped_payload)
                requests += 1
                total_bytes += len(all_raw)
                details.update({"unscoped_http_status": all_status,
                                "unscoped_final_url": all_final,
                                "unscoped_seconds": round(all_elapsed, 3)})
                if all_error:
                    details["unscoped_error"] = all_error
                if all_status == 200:
                    try:
                        all_unify = classify_unify(json.loads(all_raw))
                    except json.JSONDecodeError:
                        all_unify = None
                    if all_unify:
                        board_status = "live" if all_unify[1] else "empty"
                        india_value = None if board_status == "live" else 0
                        return _row(url, board_status, checked_at, status, requests,
                                    total_bytes, india_value, variant, confidence, details)
                return _row(url, "no_verdict", checked_at, status, requests, total_bytes,
                            None, variant, 0.0, details)
        if classic:
            # The India page proved a classic board but had no rows.  Check the unscoped listing
            # before calling the board empty.
            all_status, all_raw, all_final, all_elapsed, all_error = _request(
                f"https://{host}{UNSCOPED_SEARCH}", timeout=timeout)
            requests += 1
            total_bytes += len(all_raw)
            details.update({"unscoped_http_status": all_status,
                            "unscoped_final_url": all_final,
                            "unscoped_seconds": round(all_elapsed, 3)})
            if all_error:
                details["unscoped_error"] = all_error
            all_classic = classify_classic(all_raw.decode("utf-8", "replace")) \
                if all_status == 200 else None
            if all_classic:
                board_status = "live" if all_classic[0] == "live" else "empty"
                india_value = None if board_status == "live" else 0
                return _row(url, board_status, checked_at, status, requests, total_bytes,
                            india_value, all_classic[2], all_classic[3], details)
            return _row(url, "no_verdict", checked_at, status, requests, total_bytes,
                        None, classic[2], 0.0, details)

    if status in (401, 403, 429):
        verdict = "blocked"
    elif status >= 500:
        verdict = "no_verdict"
    else:
        verdict = "rejected"
    details["body_prefix"] = re.sub(r"\s+", " ", body[:300])
    return _row(url, verdict, checked_at, status, requests, total_bytes,
                None, None, 0.2 if verdict == "rejected" else 0.0, details)


def _row(url, status, checked_at, http_status, requests, size, india_jobs, variant,
         confidence, details):
    return {"canonical_url": url, "ats_platform": "successfactors", "status": status,
            "checked_at": checked_at, "http_status": http_status,
            "india_jobs": india_jobs, "requests_per_visit": requests,
            "bytes_per_visit": size, "variant": variant, "confidence": confidence,
            "details_json": json.dumps(details, sort_keys=True, separators=(",", ":"))}


def _open_state(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(path)
    cx.execute("""CREATE TABLE IF NOT EXISTS results (
        canonical_url TEXT PRIMARY KEY, result_json TEXT NOT NULL, checked_at TEXT NOT NULL)""")
    return cx


FIELDS = ("canonical_url", "ats_platform", "status", "checked_at", "http_status",
          "india_jobs", "requests_per_visit", "bytes_per_visit", "variant", "confidence",
          "details_json")


def _write_output(cx, output: Path, allowed_urls=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.loads(row[0]) for row in cx.execute(
        "SELECT result_json FROM results ORDER BY canonical_url")]
    if allowed_urls is not None:
        allowed = set(allowed_urls)
        rows = [row for row in rows if row["canonical_url"] in allowed]
    with output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--snapshot-dir", type=Path, default=DEFAULT_SNAPSHOT)
    ap.add_argument("--out", type=Path, default=Path("data/successfactors_validations.csv"))
    ap.add_argument("--checkpoint", type=Path,
                    default=Path("data/successfactors_validation.db"))
    ap.add_argument("--limit", type=int, default=0,
                    help="maximum candidates in inventory order; 0 means all")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=25.0)
    ap.add_argument("--retry-complete", action="store_true")
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args(argv)
    if not args.execute:
        raise SystemExit("refusing network access without --execute")
    if args.concurrency < 1 or args.concurrency > 16:
        raise SystemExit("--concurrency must be between 1 and 16")

    inv = _open_inventory(args.db, args.snapshot_dir)
    try:
        candidates = [row[0] for row in inv.cx.execute(
            "SELECT canonical_url FROM boards WHERE platform='successfactors' "
            "ORDER BY canonical_url").fetchall()]
    finally:
        inv.close()
    if args.limit:
        candidates = candidates[:args.limit]
    state = _open_state(args.checkpoint)
    done = set() if args.retry_complete else {row[0] for row in state.execute(
        "SELECT canonical_url FROM results")}
    pending = [url for url in candidates if url not in done]
    print(json.dumps({"candidates": len(candidates), "already_complete": len(done & set(candidates)),
                      "pending": len(pending)}, indent=2), flush=True)
    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            futures = {pool.submit(validate, url, timeout=args.timeout): url for url in pending}
            for number, future in enumerate(as_completed(futures), 1):
                row = future.result()
                state.execute("INSERT OR REPLACE INTO results VALUES (?,?,?)", [
                    row["canonical_url"], json.dumps(row, sort_keys=True,
                                                     separators=(",", ":")), row["checked_at"]])
                state.commit()
                if number % 25 == 0 or row["status"] in {"live", "empty"}:
                    print(f"[{number}/{len(pending)}] {urlsplit(row['canonical_url']).hostname}: "
                          f"{row['status']} {row['variant'] or '-'} india={row['india_jobs']}",
                          flush=True)
    finally:
        _write_output(state, args.out, candidates)
        counts = {}
        candidate_set = set(candidates)
        for (url, raw) in state.execute("SELECT canonical_url, result_json FROM results"):
            if url not in candidate_set:
                continue
            status = json.loads(raw)["status"]
            counts[status] = counts.get(status, 0) + 1
        state.close()
    print(json.dumps({"output": str(args.out), "checkpoint": str(args.checkpoint),
                      "status_counts": counts}, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
