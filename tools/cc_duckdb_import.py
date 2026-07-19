"""Common Crawl (via DuckDB) board discovery for the India-native ATS platforms.

This is the SecurityTrails fallback (ST has no free tier anymore). It queries Common Crawl's
public columnar URL index directly from S3 with DuckDB -- no AWS account, no download of the
300 GB index: DuckDB reads only the Parquet byte-ranges that match, using the index's SURT sort
so `url_host_registered_domain = 'keka.com'` prunes to a handful of row-groups.

RUN IT IN GOOGLE COLAB (datacenter bandwidth to S3 >> a home laptop; the work is network-bound,
not CPU-bound). In a Colab cell:

    !pip install -q duckdb pymongo
    # upload this file (or paste it), then:
    import cc_duckdb_import as cc
    cc.run(crawl="CC-MAIN-2026-XX",                 # <- a RECENT crawl id (see note below)
           mongo_uri="mongodb+srv://...",           # your Atlas URI (Colab can reach it)
           execute=False)                           # False = preview; True = upsert Mongo

Find the latest crawl id at https://commoncrawl.org/get-started (or
https://index.commoncrawl.org/collinfo.json) -- they look like CC-MAIN-2026-13.

COVERAGE CAVEAT: Common Crawl is a web CRAWL, not passive DNS -- it finds tenants whose careers
pages CC actually crawled. That's broader than HTTP Archive (CC crawls far more of the web) but
LESS complete than passive DNS. Expect partial coverage of the low-traffic long tail; top up the
rest later via aggregator-outbound-link harvesting. Wildcards don't matter here (CC indexes real
URLs, not certs), so unlike Certificate Transparency this actually works.

The rest (slug extraction, infra filtering, catalog upsert + version stamp) is identical to the
BigQuery/SecurityTrails path, so the server's registry reconcile syncs the results the same way.
"""
import argparse
import gzip
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

PLATFORMS = {
    "zr": {"base": "zohorecruit.com", "board_url": "https://{slug}.zohorecruit.com/jobs/Careers"},
    "ke": {"base": "keka.com",        "board_url": "https://{slug}.keka.com/careers/"},
    "gt": {"base": "greythr.com",     "board_url": "https://{slug}.greythr.com/hire/jobs"},
    "zp": {"base": "zappyhire.com",   "board_url": "https://recruitcareers.zappyhire.com/{slug}",
           "backend": "zappyhire-multitenant-be-prod"},
}
_INFRA = {
    "www", "app", "apps", "api", "apis", "admin", "portal", "my", "account", "accounts",
    "dashboard", "login", "auth", "sso", "id", "mail", "email", "smtp", "imap", "webmail",
    "mx", "ns", "ns1", "ns2", "dns", "vpn", "cdn", "static", "assets", "img", "images", "media",
    "files", "download", "downloads", "docs", "doc", "help", "support", "status", "blog", "news",
    "careers", "career", "jobs", "job", "dev", "test", "testing", "qa", "staging", "stage",
    "demo", "sandbox", "uat", "preprod", "beta", "alpha", "internal", "corp", "office", "git",
    "gitlab", "jenkins", "ci", "grafana", "metrics", "monitor", "kibana", "elastic", "redis",
    "db", "database", "cache", "proxy", "gateway", "lb", "autodiscover", "cpanel", "whm",
    "webdisk", "ftp", "sftp", "ssh", "relay", "go", "w1", "w2", "w3", "explore", "academy",
    "university", "community", "developers", "wiki", "hr", "signup", "signin", "trial", "book",
    "get", "start", "getstarted", "pricing", "product", "products", "partners", "partner",
}
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


def extract_slug(host, cfg):
    base = cfg["base"]
    if not host.endswith("." + base):
        return None
    prefix = host[: -(len(base) + 1)]
    backend = cfg.get("backend")
    if backend:
        if not prefix.endswith("." + backend):
            return None
        prefix = prefix[: -(len(backend) + 1)]
    if "." in prefix or "*" in prefix or prefix in _INFRA or not _SLUG_RE.match(prefix):
        return None
    return prefix


def _connect_duckdb():
    import duckdb
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs;")   # we read via https:// -> anonymous, no S3 LIST
    return con


def cc_index_files(crawl, subset="warc"):
    """The columnar-index parquet file URLs for a crawl, from CC's published manifest. We use the
    manifest instead of an S3 glob because the bucket FORBIDS anonymous LIST (403) -- but
    anonymous GET of each file over https://data.commoncrawl.org works fine."""
    manifest = f"https://data.commoncrawl.org/crawl-data/{crawl}/cc-index-table.paths.gz"
    with urllib.request.urlopen(manifest, timeout=60) as r:
        paths = gzip.decompress(r.read()).decode().splitlines()
    base = "https://data.commoncrawl.org/"
    files = [base + p.strip() for p in paths
             if p.strip().endswith(".parquet") and f"subset={subset}" in p]
    if not files:
        raise RuntimeError(f"no index files in manifest for {crawl} (bad crawl id? check collinfo.json)")
    return files


def query_cc(base_domain, files, con):
    """Distinct hostnames under base_domain. Reads the explicit file list (no glob -> no S3
    LIST); DuckDB prunes to the row-groups whose url_host_registered_domain covers the domain."""
    sql = ("SELECT DISTINCT url_host_name FROM read_parquet(?) "
           "WHERE url_host_registered_domain = ?")
    rows = con.execute(sql, [files, base_domain]).fetchall()
    return {r[0].strip().lower() for r in rows if r[0]}


def discover(code, files, con):
    cfg = PLATFORMS[code]
    print(f"[cc] {code}: scanning {len(files)} index files for {cfg['base']} ...")
    subs = query_cc(cfg["base"], files, con)
    boards, seen = [], set()
    for host in subs:
        slug = extract_slug(host, cfg)
        if not slug or slug in seen:
            continue
        seen.add(slug)
        boards.append({"_id": f"{code}:{slug}", "ats": code, "slug": slug,
                       "board_url": cfg["board_url"].format(slug=slug)})
    print(f"[{code}] {len(subs)} crawled hostnames -> {len(boards)} clean tenant boards")
    return boards


def upsert_mongo(boards, mongo_uri, db_name):
    from pymongo import MongoClient, UpdateOne
    db = MongoClient(mongo_uri)[db_name]
    now = datetime.now(timezone.utc)
    ops = [UpdateOne(
        {"_id": b["_id"]},
        {"$set": {"ats": b["ats"], "slug": b["slug"], "board_url": b["board_url"],
                  "source": "commoncrawl", "updated_at": now},
         "$setOnInsert": {"has_india": False, "is_active": True, "added_at": now,
                          "total_count": 0, "india_count": 0}},
        upsert=True) for b in boards]
    res = db["ats_boards"].bulk_write(ops, ordered=False)
    db["registry_meta"].update_one({"_id": "ats_boards_version"},
        {"$set": {"version": int(time.time()), "updated_at": now}}, upsert=True)
    return {"upserted_new": res.upserted_count, "matched_existing": res.matched_count, "total": len(boards)}


def run(crawl, mongo_uri=None, db_name="content_pipeline", platforms=None, execute=False, sample=25):
    """Colab-friendly entry point. Discovers boards for `platforms` (default all 4) and, if
    execute=True, upserts them into Mongo + stamps the version."""
    codes = platforms or list(PLATFORMS)
    con = _connect_duckdb()
    files = cc_index_files(crawl)
    print(f"[cc] {crawl}: {len(files)} index files (via manifest, anonymous GET)")
    boards = []
    for code in codes:
        try:
            boards.extend(discover(code, files, con))
        except Exception as e:
            print(f"[{code}] FAILED: {type(e).__name__}: {e}")
    if not boards:
        print("no boards discovered.")
        return []
    by = {}
    for b in boards:
        by[b["ats"]] = by.get(b["ats"], 0) + 1
    print(f"\nTOTAL {len(boards)} boards: {by}")
    for b in boards[:sample]:
        print(f"  {b['_id']:<28} {b['board_url']}")
    if execute:
        if not mongo_uri:
            raise ValueError("mongo_uri is required when execute=True")
        print("\nupsert:", upsert_mongo(boards, mongo_uri, db_name))
        print("Done -- the server's registry reconcile will sync these on its next tick.")
    else:
        print("\n(preview only -- pass execute=True to upsert into Mongo)")
    return boards


def main():
    ap = argparse.ArgumentParser(description="Common Crawl (DuckDB) -> Mongo ats_boards")
    ap.add_argument("--crawl", required=True, help="Common Crawl id, e.g. CC-MAIN-2026-13")
    ap.add_argument("--platform", choices=list(PLATFORMS) + ["all"], default="all")
    ap.add_argument("--sample", type=int, default=25)
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--mongo-uri", default=os.getenv("MONGO_URI"))
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    args = ap.parse_args()
    codes = list(PLATFORMS) if args.platform == "all" else [args.platform]
    if args.execute and not args.mongo_uri:
        sys.exit("ERROR: --mongo-uri (or MONGO_URI) required for --execute.")
    run(args.crawl, mongo_uri=args.mongo_uri, db_name=args.db_name, platforms=codes,
        execute=args.execute, sample=args.sample)


if __name__ == "__main__":
    main()
