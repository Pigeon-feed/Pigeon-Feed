"""Bounded, resumable company-site -> ATS board discovery.

The input is one company domain per line (Tranco/Wikidata/VC portfolios/etc.).  For each domain,
the tool checks a small set of public career paths plus same-site career links found on the home
page, extracts ATS URLs/fingerprints, and writes a CSV for ``board_inventory.py ingest``.

This is an offline laptop tool.  It never writes Mongo and requires ``--execute`` before making
network requests.  A SQLite checkpoint prevents completed domains from being fetched again.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from board_url_extract import Finding, extract_findings


UA = "PigeonFeed-board-discovery/1.0 (+https://github.com/Pigeon-feed/Pigeon-Feed)"
DEFAULT_PATHS = ("/careers", "/career", "/jobs", "/join-us", "/work-with-us")
CAREER_WORDS = re.compile(r"(?:career|jobs?|join[-_ ]?(?:us|our[-_ ]?team)|work[-_ ]?with[-_ ]?us)", re.I)


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls = []

    def handle_starttag(self, _tag, attrs):
        for key, value in attrs:
            if key.lower() in {"href", "src", "action", "data-src", "data-url"} and value:
                self.urls.append(value)


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def clean_domain(raw: str) -> str | None:
    value = raw.strip()
    if not value or value.startswith("#") or (" " in value and "://" not in value):
        return None
    if "://" not in value:
        value = "https://" + value
    try:
        host = (urlsplit(value).hostname or "").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        return None
    if "." not in host or len(host) > 253:
        return None
    return host.removeprefix("www.")


def load_domains(path: Path, limit: int) -> list[str]:
    seen, domains = set(), []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        domain = clean_domain(line)
        if domain and domain not in seen:
            seen.add(domain)
            domains.append(domain)
            if limit and len(domains) >= limit:
                break
    return domains


def _read_response(url: str, timeout: float, max_bytes: int):
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*;q=0.5"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            data = data[:max_bytes]
        content_type = response.headers.get_content_type()
        encoding = response.headers.get_content_charset() or "utf-8"
        return response.geturl(), response.status, content_type, data.decode(encoding, "replace")


def _robots(domain: str, timeout: float):
    parser = urllib.robotparser.RobotFileParser()
    parser.set_url(f"https://{domain}/robots.txt")
    try:
        _url, status, _ctype, text = _read_response(parser.url, timeout, 512_000)
        if status == 200:
            parser.parse(text.splitlines())
            return parser
    except Exception:
        pass
    return None


def _same_site_career_links(text: str, page_url: str, domain: str) -> list[str]:
    parser = Links()
    try:
        parser.feed(text)
    except Exception:
        return []
    links = []
    for raw in parser.urls:
        url = urljoin(page_url, raw)
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if host == domain and CAREER_WORDS.search(parsed.path + "?" + parsed.query):
            links.append(url)
    return sorted(set(links))


def crawl_domain(domain: str, *, timeout: float, max_bytes: int, max_pages: int,
                 respect_robots: bool) -> dict:
    started = time.monotonic()
    robot = _robots(domain, timeout) if respect_robots else None
    queue = [f"https://{domain}/"] + [f"https://{domain}{path}" for path in DEFAULT_PATHS]
    visited, findings, errors = set(), [], []
    while queue and len(visited) < max_pages:
        url = queue.pop(0)
        key = url.split("#", 1)[0]
        if key in visited:
            continue
        visited.add(key)
        if robot and not robot.can_fetch(UA, url):
            errors.append(f"robots_disallowed:{urlsplit(url).path}")
            continue
        try:
            final_url, status, content_type, text = _read_response(url, timeout, max_bytes)
            if status != 200:
                errors.append(f"http_{status}:{urlsplit(url).path}")
                continue
            if content_type not in {"text/html", "application/xhtml+xml", "text/plain",
                                    "application/json", "application/javascript",
                                    "text/javascript"}:
                errors.append(f"content_{content_type}:{urlsplit(url).path}")
                continue
            findings.extend(extract_findings(text, source_url=final_url,
                                             source_context=f"{domain} {final_url}"))
            if len(visited) == 1:
                discovered = _same_site_career_links(text, final_url, domain)
                queue = discovered + queue
        except urllib.error.HTTPError as exc:
            errors.append(f"http_{exc.code}:{urlsplit(url).path}")
        except Exception as exc:
            # Keep the bounded exception reason: a bare ``URLError`` makes a sandbox/network
            # outage indistinguishable from a bad company site and can invalidate a whole run.
            reason = " ".join(str(exc).split())[:160]
            errors.append(f"{type(exc).__name__}:{reason}:{urlsplit(url).path}")
    unique = {(row.ats_platform, row.canonical_url, row.evidence_url): row for row in findings}
    return {"domain": domain, "status": "done", "pages": len(visited),
            "findings": [asdict(unique[key]) for key in sorted(unique)],
            "errors": errors[:20], "seconds": round(time.monotonic() - started, 3)}


def _open_state(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(path)
    cx.execute("""CREATE TABLE IF NOT EXISTS domains (
        run_key TEXT NOT NULL, domain TEXT NOT NULL, status TEXT NOT NULL,
        checked_at TEXT NOT NULL, pages INTEGER NOT NULL, findings INTEGER NOT NULL,
        seconds REAL NOT NULL, error_json TEXT,
        PRIMARY KEY (run_key, domain))""")
    cx.execute("""CREATE TABLE IF NOT EXISTS findings (
        run_key TEXT NOT NULL, domain TEXT NOT NULL, canonical_url TEXT NOT NULL,
        ats_platform TEXT NOT NULL, evidence_url TEXT NOT NULL, fingerprint TEXT NOT NULL,
        source_context TEXT,
        PRIMARY KEY (run_key, domain, canonical_url, evidence_url))""")
    return cx


def _write_output(cx, run_key: str, output: Path):
    output.parent.mkdir(parents=True, exist_ok=True)
    rows = cx.execute("""SELECT canonical_url, ats_platform, evidence_url, fingerprint,
                                source_context
                         FROM findings WHERE run_key=?
                         ORDER BY ats_platform, canonical_url, evidence_url""", [run_key])
    with output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(("canonical_url", "ats_platform", "evidence_url", "fingerprint",
                         "source_context"))
        writer.writerows(rows)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", type=Path, help="one company domain per line")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--checkpoint", type=Path, default=Path("data/career_page_discovery.db"))
    ap.add_argument("--source-version", required=True,
                    help="immutable input/crawl revision used for resume isolation")
    ap.add_argument("--limit", type=int, default=1000,
                    help="maximum ranked input domains; 0 means every input domain")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--timeout", type=float, default=12.0)
    ap.add_argument("--max-bytes", type=int, default=2_000_000)
    ap.add_argument("--max-pages-per-domain", type=int, default=5)
    ap.add_argument("--ignore-robots", action="store_true")
    ap.add_argument("--retry-complete", action="store_true")
    ap.add_argument("--execute", action="store_true",
                    help="required safety latch: fetch public company pages")
    args = ap.parse_args(argv)
    if not args.execute:
        raise SystemExit("refusing network access without --execute")
    if args.concurrency < 1 or args.concurrency > 32:
        raise SystemExit("--concurrency must be between 1 and 32")

    input_sha = hashlib.sha256(args.input.read_bytes()).hexdigest()
    run_key = hashlib.sha256(f"{args.source_version}\0{input_sha}".encode()).hexdigest()
    domains = load_domains(args.input, args.limit)
    cx = _open_state(args.checkpoint)
    done = set() if args.retry_complete else {row[0] for row in cx.execute(
        "SELECT domain FROM domains WHERE run_key=? AND status='done'", [run_key])}
    pending = [domain for domain in domains if domain not in done]
    print(json.dumps({"input_domains": len(domains), "already_complete": len(done & set(domains)),
                      "pending": len(pending), "run_key": run_key}, indent=2), flush=True)

    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            futures = {pool.submit(crawl_domain, domain, timeout=args.timeout,
                                   max_bytes=args.max_bytes,
                                   max_pages=args.max_pages_per_domain,
                                   respect_robots=not args.ignore_robots): domain
                       for domain in pending}
            for number, future in enumerate(as_completed(futures), 1):
                result = future.result()
                checked_at = utc_now()
                cx.execute("DELETE FROM findings WHERE run_key=? AND domain=?",
                           [run_key, result["domain"]])
                cx.executemany("INSERT OR REPLACE INTO findings VALUES (?,?,?,?,?,?,?)", [
                    [run_key, result["domain"], row["canonical_url"], row["ats_platform"],
                     row["evidence_url"], row["fingerprint"], row["source_context"]]
                    for row in result["findings"]])
                cx.execute("INSERT OR REPLACE INTO domains VALUES (?,?,?,?,?,?,?,?)", [
                    run_key, result["domain"], result["status"], checked_at, result["pages"],
                    len(result["findings"]), result["seconds"],
                    json.dumps(result["errors"], separators=(",", ":"))])
                cx.commit()
                if number % 25 == 0 or result["findings"]:
                    print(f"[{number}/{len(pending)}] {result['domain']}: "
                          f"pages={result['pages']} findings={len(result['findings'])}",
                          flush=True)
    finally:
        _write_output(cx, run_key, args.out)
        counts = cx.execute("""SELECT count(*), coalesce(sum(findings), 0),
                                      coalesce(sum(pages), 0)
                               FROM domains WHERE run_key=?""", [run_key]).fetchone()
        cx.close()
    print(json.dumps({"completed_domains": counts[0], "findings": counts[1],
                      "pages": counts[2], "output": str(args.out),
                      "checkpoint": str(args.checkpoint)}, indent=2))


if __name__ == "__main__":
    main()
