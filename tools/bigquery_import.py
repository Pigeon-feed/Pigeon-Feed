"""BigQuery (HTTP Archive) -> Mongo board catalog.

RUN THIS FOR WORKDAY. For the other ten platforms it is no longer worth the quota.

That is a measured claim, not an opinion. HTTP Archive crawls exactly TWO pages per site (root +
one secondary) from CrUX's list of popular ORIGINS, which splits our platforms cleanly:

    path-based (gh/lv/as/sr/wk)   every tenant shares ONE origin -> only that origin's root is
                                  crawled -> a board is seen only when a company's own site fires
                                  the embed request on one of its two crawled pages.
                                  Measured 2026-07: 92 Greenhouse boards.
                                  Wayback, for the same platform: 6,420.

    subdomain (wd, and bz/ke/zr)  every tenant is its OWN origin -> CrUX lists it -> HTTP Archive
                                  crawls it directly. Measured 2026-07: 1,237 Breezy, 176 Workday.

Workday is also the one platform where probing is genuinely bad: it throttles to ~2.5 req/s and
cuts us off within ~8k probes, and the site segment (External / Careers / External_Careers / ...)
has to be GUESSED from a list, whereas HTTP Archive records the real one. Prod holds 76 Workday
boards today, so a few hundred is still a large relative win.

TWO WAYS TO RUN IT

  A. BROWSER ONLY -- no gcloud, no ADC, no Python client. Recommended.
       python tools/bigquery_import.py --print-sql workday      # paste into the BQ console
       ...run it, "Save results" -> JSON or CSV, download...
       python tools/bigquery_import.py --load-workday ~/Downloads/results.json \
              --target prod --execute
     The loader accepts JSON array, NDJSON or CSV, dedupes by (tenant, site), and stamps the
     registry version so the server's reconcile picks the boards up on its next tick.

  B. FROM THIS MACHINE (needs `pip install google-cloud-bigquery` + `gcloud auth
     application-default login`, and a GCP project with NO billing account = Sandbox, which
     cannot charge you -- an over-budget query simply fails):
       python tools/bigquery_import.py --project MY_SANDBOX --list-dates          # free
       python tools/bigquery_import.py --project MY_SANDBOX --crawl-date 2026-06-01
       python tools/bigquery_import.py --project MY_SANDBOX --crawl-date 2026-06-01 \
              --only workday --target prod --execute

COST. The free tier is 1 TB of scanned bytes per month. `WHERE date = @crawl_date` is the single
biggest lever -- it prunes to one partition. Never remove it, and check the byte estimate shown
above the console's Run button before running.

The SQL is a validated STARTING POINT: HTTP Archive's schema and ATS URL shapes both drift, so
sample the output and sanity-check the captures before writing to Mongo.
"""
import argparse
import os
import sys
import time
from datetime import datetime, timezone


def _load_repo_env():
    """Best-effort load of feed/.env so --target dev|prod works with no manual exports."""
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.exists(env_path):
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
        return
    except Exception:
        pass
    for raw in open(env_path, encoding="utf-8").read().splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

# ATS platform code -> board_url template (codes match src/sources/ats.py FETCHERS).
ATS_BOARD_URL = {
    "gh": "https://boards.greenhouse.io/{slug}",
    "lv": "https://jobs.lever.co/{slug}",
    "as": "https://jobs.ashbyhq.com/{slug}",
    "sr": "https://careers.smartrecruiters.com/{slug}",
    "wk": "https://apply.workable.com/{slug}",
    "bz": "https://{slug}.breezy.hr",
}

# Extract {platform, slug} from the ATS request URLs a crawled page fires; LEFT JOIN pages for
# the CrUX rank. Partition-pruned (single date + client) -- that WHERE date=... is the biggest
# cost lever; keep it.
SQL_ATS = r"""
WITH ats_req AS (
  SELECT
    page,
    CASE
      WHEN url LIKE '%greenhouse.io/%'       THEN 'gh'
      WHEN url LIKE '%jobs.lever.co/%'       THEN 'lv'
      WHEN url LIKE '%ashbyhq.com/%'         THEN 'as'
      WHEN url LIKE '%smartrecruiters.com/%' THEN 'sr'
      WHEN url LIKE '%apply.workable.com/%'  THEN 'wk'
      WHEN url LIKE '%.breezy.hr%'           THEN 'bz'
    END AS ats,
    COALESCE(
      REGEXP_EXTRACT(url, r'(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board/?\?(?:[^&]*&)*for=)?([A-Za-z0-9][A-Za-z0-9._-]+)'),
      REGEXP_EXTRACT(url, r'jobs\.lever\.co/([A-Za-z0-9][A-Za-z0-9._-]+)'),
      REGEXP_EXTRACT(url, r'ashbyhq\.com/(?:posting-api/job-board/)?([A-Za-z0-9][A-Za-z0-9._-]+)'),
      REGEXP_EXTRACT(url, r'smartrecruiters\.com/(?:v1/companies/)?([A-Za-z0-9][A-Za-z0-9._-]+)'),
      REGEXP_EXTRACT(url, r'apply\.workable\.com/(?:api/v1/widget/accounts/)?([A-Za-z0-9][A-Za-z0-9._-]+)'),
      REGEXP_EXTRACT(url, r'https?://([A-Za-z0-9][A-Za-z0-9-]+)\.breezy\.hr')
    ) AS slug
  FROM `httparchive.crawl.requests`
  WHERE date = @crawl_date AND client = 'desktop'
    AND (url LIKE '%greenhouse.io/%' OR url LIKE '%jobs.lever.co/%' OR url LIKE '%ashbyhq.com/%'
         OR url LIKE '%smartrecruiters.com/%' OR url LIKE '%apply.workable.com/%' OR url LIKE '%.breezy.hr%')
)
SELECT r.ats, LOWER(r.slug) AS slug, ANY_VALUE(r.page) AS example_page, MIN(p.rank) AS rank
FROM ats_req r
LEFT JOIN `httparchive.crawl.pages` p ON p.date = @crawl_date AND p.client = 'desktop' AND p.page = r.page
WHERE r.ats IS NOT NULL AND r.slug IS NOT NULL AND LENGTH(r.slug) BETWEEN 2 AND 60
  AND LOWER(r.slug) NOT IN ('embed','api','v1','v0','job_board','job-boards','boards','www',
                            'careers','jobs','widget','accounts','posting-api','assets','static',
                            'cdn-cgi','healthcheck','favicon.ico','robots.txt','sitemap.xml')
GROUP BY r.ats, slug
"""

# Extract Workday {host, tenant, site} from the careers links big enterprises expose. Same
# partition/client pruning. tenant is lowercased; SITE keeps its original case (Workday sites are
# case-sensitive). The registry key is tenant/site (matches the existing workday_boards _ids).
# =============================================================================================
# WORKDAY -- the ONE thing BigQuery is still clearly the best tool for. Read this before running.
# =============================================================================================
#
# WHY BIGQUERY IS WEAK FOR MOST PLATFORMS AND STRONG FOR WORKDAY
#
# HTTP Archive crawls exactly TWO pages per site (the root plus one secondary page) from the CrUX
# list of real-user-popular ORIGINS. That single fact decides everything:
#
#   path-based boards      boards.greenhouse.io/acme    all tenants share ONE origin, so CrUX has
#                                                       one entry and only its root is crawled. A
#                                                       board is seen only if a company's own site
#                                                       fires the embed request on one of its two
#                                                       crawled pages -- usually /careers, which is
#                                                       neither. Measured 2026-07: 92 Greenhouse
#                                                       boards, where Wayback gave 6,420.
#
#   subdomain boards       acme.wd1.myworkdayjobs.com   each tenant is ITS OWN ORIGIN. CrUX lists
#                                                       it, HTTP Archive crawls it directly. This
#                                                       is the shape BigQuery handles well.
#
# Workday is the second shape, AND it solves something probing cannot: the site segment. Probing
# has to guess the site name from a fixed list (External, Careers, External_Careers, ...), while
# HTTP Archive records the real one. Probing measured 0.73% hits at ~2.5 req/s with constant
# throttling; this query returns exact (host, tenant, site) triples in one pass.
#
# EXPECTATION, GROUNDED: the 2026-07 run produced 176 Workday boards. Expect the same order of
# magnitude -- hundreds, not thousands. Prod holds 76 today, so it is still a large relative win.
#
# HOW TO RUN IT (BigQuery Sandbox, no billing account, free 1 TB/month)
#   1. console.cloud.google.com -> new project (no billing = Sandbox; it CANNOT charge you)
#   2. BigQuery -> SQL workspace -> paste the query below, replacing @crawl_date with a literal
#      such as DATE '2026-06-01'. Find valid dates with:
#         SELECT DISTINCT partition_id FROM `httparchive.crawl.INFORMATION_SCHEMA.PARTITIONS`
#         WHERE table_name='requests' ORDER BY 1 DESC LIMIT 10;
#      (that metadata query is free -- 0 bytes scanned)
#   3. Check the byte estimate shown ABOVE the Run button before running. One month of
#      crawl.requests filtered to one date is the cheapest useful shape; the date filter is the
#      single biggest cost lever, so never remove it.
#   4. Run -> "Save results" -> JSON (or CSV). Download it.
#   5. Load it with NO further BigQuery access needed:
#         python tools/bigquery_import.py --load-workday ~/Downloads/results.json --target prod --execute
#
# The dropped `client` filter is deliberate: the earlier query pinned client='desktop', which
# discards the entire mobile crawl for no benefit -- a tenant is a tenant on either. Deduping by
# (host, tenant, site) makes the union free.
SQL_WORKDAY = r"""
WITH wd_req AS (
  SELECT
    page AS req_page,
    REGEXP_EXTRACT(url, r'^https?://([^/]+\.myworkdayjobs\.com)') AS host,
    REGEXP_EXTRACT(url, r'^https?://([^.]+)\.(?:wd[0-9]+\.)?myworkdayjobs\.com') AS tenant,
    -- the locale segment (en-US, en-GB, ...) is optional and is NOT the site
    REGEXP_EXTRACT(url, r'^https?://[^/]+/(?:[a-z]{2}-[A-Za-z]{2,4}/)?([^/?#]+)') AS site
  FROM `httparchive.crawl.requests`
  WHERE date = @crawl_date AND url LIKE '%.myworkdayjobs.com/%'
)
SELECT LOWER(host) AS host, LOWER(tenant) AS tenant, site,
       ANY_VALUE(req_page) AS example_page, MIN(p.rank) AS rank
FROM wd_req r
LEFT JOIN `httparchive.crawl.pages` p ON p.date = @crawl_date AND p.page = r.req_page
WHERE host IS NOT NULL AND tenant IS NOT NULL AND site IS NOT NULL
  -- `wd1`/`wd103` are Workday's own cluster labels, never a customer
  AND tenant NOT LIKE 'wd%'
  -- asset and API routes that sit where the site segment would be
  AND LOWER(site) NOT IN ('wday','js','css','images','img','assets','static','fonts',
                          'favicon.ico','api','robots.txt','sitemap.xml','en-us','en-gb',
                          'health','ping','favicon.png','manifest.json')
  AND LENGTH(site) BETWEEN 2 AND 80
GROUP BY host, tenant, site
"""


def run_query(project, sql, crawl_date, max_gb, dry_run, label):
    from google.cloud import bigquery
    client = bigquery.Client(project=project)
    cfg = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("crawl_date", "DATE", crawl_date)],
        maximum_bytes_billed=int(max_gb * 1024**3),   # hard ceiling: query fails, never a bill
        use_query_cache=True, dry_run=dry_run)
    job = client.query(sql, job_config=cfg)
    if dry_run:
        gb = (job.total_bytes_processed or 0) / 1024**3
        print(f"[dry-run:{label}] would scan ~{gb:.1f} GB (cap {max_gb} GB; free tier 1024 GB/month).")
        return None
    return job.result()


def list_dates(project):
    """Print the most recent available crawl partitions.

    Uses INFORMATION_SCHEMA.PARTITIONS — a metadata-only query that costs $0 (0 bytes scanned).
    """
    from google.cloud import bigquery
    client = bigquery.Client(project=project)
    sql = """
        SELECT DISTINCT partition_id
        FROM `httparchive.crawl.INFORMATION_SCHEMA.PARTITIONS`
        WHERE table_name = 'requests'
          AND partition_id != '__NULL__'
          AND PARSE_DATE('%Y%m%d', partition_id) >= DATE_SUB(CURRENT_DATE(), INTERVAL 120 DAY)
        ORDER BY partition_id DESC
    """
    # No maximum_bytes_billed needed — INFORMATION_SCHEMA queries are free (metadata only).
    for row in client.query(sql).result():
        # partition_id is YYYYMMDD; reformat to YYYY-MM-01 (the crawl.requests date column format)
        pid = row["partition_id"]
        formatted = f"{pid[:4]}-{pid[4:6]}-{pid[6:]}"
        print("  crawl date:", formatted)


def rows_to_ats_boards(rows):
    seen, boards = set(), []
    for r in rows:
        ats, slug = r["ats"], r["slug"]
        if not ats or not slug or ats not in ATS_BOARD_URL or f"{ats}:{slug}" in seen:
            continue
        seen.add(f"{ats}:{slug}")
        boards.append({"_id": f"{ats}:{slug}", "ats": ats, "slug": slug,
                       "board_url": ATS_BOARD_URL[ats].format(slug=slug), "rank": r.get("rank")})
    return boards


def rows_to_workday_boards(rows):
    seen, boards = set(), []
    for r in rows:
        host, tenant, site = r["host"], r["tenant"], r["site"]
        if not (host and tenant and site):
            continue
        _id = f"{tenant}/{site}"                    # matches existing workday_boards _ids
        if _id in seen:
            continue
        seen.add(_id)
        boards.append({"_id": _id, "host": host, "tenant": tenant, "site": site,
                       "company_name": str(tenant).title(), "rank": r.get("rank")})
    return boards


def _upsert(db, coll, boards, identity_fields, version_id):
    """Shared upsert: refresh identity + rank, $setOnInsert preserves discovered polling state,
    stamp the registry version so the server's reconcile detects the change."""
    from pymongo import UpdateOne
    now = datetime.now(timezone.utc)
    ops = [UpdateOne(
        {"_id": b["_id"]},
        {"$set": {**{k: b[k] for k in identity_fields}, "rank": b["rank"],
                  "source": "bigquery", "updated_at": now},
         "$setOnInsert": {"has_india": False, "is_active": True, "added_at": now,
                          "total": 0, "india_count": 0}},
        upsert=True) for b in boards]
    res = db[coll].bulk_write(ops, ordered=False)
    db["registry_meta"].update_one({"_id": version_id},
        {"$set": {"version": int(time.time()), "updated_at": now, "boards": len(boards)}}, upsert=True)
    return {"upserted_new": res.upserted_count, "matched_existing": res.matched_count, "total": len(boards)}


def load_workday_file(path):
    """Read a BigQuery console export (JSON array, NDJSON, or CSV) into board dicts.

    Exists so the query can be run entirely in the browser -- no gcloud, no ADC, no Python client,
    no Sandbox setup on this machine. Click "Save results", download, point this at the file.
    Accepts all three export shapes because the console offers all three and it is not obvious
    which one you picked an hour later.
    """
    import csv as _csv
    import json as _json
    rows = []
    with open(path, encoding="utf-8-sig") as fh:
        head = fh.read(1)
        fh.seek(0)
        if head == "[":                                   # JSON array
            rows = _json.load(fh)
        elif head == "{":                                 # NDJSON, one object per line
            rows = [_json.loads(l) for l in fh if l.strip()]
        else:                                             # CSV
            rows = list(_csv.DictReader(fh))
    boards = rows_to_workday_boards(rows)
    print(f"[load] {len(rows):,} rows in file -> {len(boards):,} distinct (tenant/site) boards")
    return boards


def main():
    ap = argparse.ArgumentParser(description="BigQuery HTTP Archive -> Mongo ats_boards + workday_boards")
    ap.add_argument("--load-workday", metavar="FILE",
                    help="import a BigQuery console export (json/ndjson/csv) of SQL_WORKDAY; "
                         "needs no BigQuery access at all")
    ap.add_argument("--print-sql", choices=["ats", "workday"],
                    help="print the query to paste into the BigQuery console, then exit")
    ap.add_argument("--project", default=os.getenv("GOOGLE_CLOUD_PROJECT"), help="BigQuery Sandbox project id")
    ap.add_argument("--crawl-date", help="crawl partition, e.g. 2026-06-01 (see --list-dates)")
    ap.add_argument("--list-dates", action="store_true", help="print recent crawl partitions and exit")
    ap.add_argument("--only", choices=["ats", "workday", "all"], default="all")
    ap.add_argument("--max-gb", type=float, default=500.0, help="per-query maximum_bytes_billed cap (GB)")
    ap.add_argument("--sample", type=int, default=0, metavar="N", help="run queries, print N rows, write NOTHING")
    ap.add_argument("--execute", action="store_true", help="run for real and UPSERT into Mongo")
    # --target makes the prod/dev choice explicit; the old default silently used MONGO_URI (prod)
    ap.add_argument("--target", choices=["dev", "prod"],
                    help="dev -> MONGO_URI_DEV, prod -> MONGO_URI")
    ap.add_argument("--mongo-uri")
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    args = ap.parse_args()
    _load_repo_env()

    # --- console paths: neither needs BigQuery credentials on this machine ---
    if args.print_sql:
        sql = SQL_ATS if args.print_sql == "ats" else SQL_WORKDAY
        print("-- paste into the BigQuery console; replace @crawl_date with a literal, e.g.:")
        print("--   DATE '2026-06-01'   (list valid dates with the free INFORMATION_SCHEMA query")
        print("--   documented above SQL_WORKDAY)")
        print(sql.replace("@crawl_date", "DATE '2026-06-01'"))
        return

    if args.load_workday:
        boards = load_workday_file(args.load_workday)
        for b in boards[: args.sample or 10]:
            print(f"   {b['_id']:<44} host={b['host']}")
        if not args.execute:
            print("\n(preview only -- pass --execute to upsert into Mongo)")
            return
        uri = args.mongo_uri or (os.getenv("MONGO_URI_DEV") if args.target == "dev"
                                 else os.getenv("MONGO_URI") if args.target == "prod" else None)
        if not uri:
            sys.exit("ERROR: --execute needs --target dev|prod (or an explicit --mongo-uri).")
        from pymongo import MongoClient
        db = MongoClient(uri)[args.db_name]
        print(f"[load] target = {(args.target or 'explicit-uri').upper()}")
        print("[workday] upsert:", _upsert(db, "workday_boards", boards,
              ("host", "tenant", "site", "company_name"), "workday_boards_version"))
        print("Done -- the server's registry reconcile syncs these on its next tick.")
        return

    if not args.project:
        sys.exit("ERROR: --project (or GOOGLE_CLOUD_PROJECT) is required.")
    if args.list_dates:
        list_dates(args.project)
        return
    if not args.crawl_date:
        sys.exit("ERROR: --crawl-date is required (run --list-dates to find the newest).")

    steps = [s for s in ("ats", "workday") if args.only in (s, "all")]
    dry = not (args.sample or args.execute)

    if dry:
        for s in steps:
            run_query(args.project, SQL_ATS if s == "ats" else SQL_WORKDAY,
                      args.crawl_date, args.max_gb, dry_run=True, label=s)
        print("Re-run with --sample N to preview rows, or --execute to write Mongo.")
        return

    db = None
    if args.execute:
        if not args.mongo_uri:
            args.mongo_uri = (os.getenv("MONGO_URI_DEV") if args.target == "dev"
                              else os.getenv("MONGO_URI") if args.target == "prod" else None)
        if args.execute and not args.mongo_uri:
            sys.exit("ERROR: --execute needs --target dev|prod (or an explicit --mongo-uri).")
        from pymongo import MongoClient
        db = MongoClient(args.mongo_uri)[args.db_name]

    for s in steps:
        rows = run_query(args.project, SQL_ATS if s == "ats" else SQL_WORKDAY,
                         args.crawl_date, args.max_gb, dry_run=False, label=s)
        if s == "ats":
            boards = rows_to_ats_boards(rows)
            by = {}
            for b in boards:
                by[b["ats"]] = by.get(b["ats"], 0) + 1
            print(f"[ats] {len(boards)} boards {by}")
            preview = [f"{b['_id']:<28} rank={b['rank']}" for b in boards[: args.sample]]
        else:
            boards = rows_to_workday_boards(rows)
            print(f"[workday] {len(boards)} boards")
            preview = [f"{b['_id']:<40} host={b['host']}" for b in boards[: args.sample]]
        for line in preview:
            print("  ", line)
        if args.execute:
            if s == "ats":
                print("[ats] upsert:", _upsert(db, "ats_boards", boards,
                      ("ats", "slug", "board_url"), "ats_boards_version"))
            else:
                print("[workday] upsert:", _upsert(db, "workday_boards", boards,
                      ("host", "tenant", "site", "company_name"), "workday_boards_version"))

    if args.execute:
        print("Done -- the server's registry reconcile syncs both on its next tick (no server touch).")
    else:
        print("(--sample: nothing written to Mongo)")


if __name__ == "__main__":
    main()
