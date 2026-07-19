"""BigQuery -> Mongo board-catalog import (run from your laptop; BigQuery Sandbox-safe).

ONE run discovers BOTH:
  * the 6 globally-detectable ATS platforms (Greenhouse/Lever/Ashby/SmartRecruiters/Workable/
    Breezy) -> Mongo `ats_boards`   (incl. the ~5,100 Lever companies CC can't see), and
  * Workday tenants (big enterprises -> high traffic -> in HTTP Archive) -> Mongo `workday_boards`.
Both stamp a `registry_meta` version so the server's registry reconcile auto-syncs them (no SSH).

It stores jobs NOWHERE in BigQuery and reads results straight through the Python client (no GCS
bucket, the only thing Sandbox blocks), so it runs in a Sandbox project (no billing account).
Sandbox can't bill you: an over-budget query just fails.

NOT covered (they wildcard their subdomains / are low-traffic): the India-native ATS
Zoho/Keka/greytHR/Zappyhire -- get those with tools/securitytrails_import.py (passive DNS).

No geo/rank filter (HTTP Archive has no country signal; rank-filtering would drop small Indian
companies) -- grab every board and store CrUX `rank` as a signal; the India filter + dormant
tier prune downstream. Captures foreign-remote roles AND Indian companies on the global platforms.

PREREQS
  pip install google-cloud-bigquery pymongo
  A Google account + a NEW GCP project WITHOUT billing (that IS Sandbox mode).
  gcloud auth application-default login

USAGE (dry-run is the default -- prints bytes only, never queries for real or writes Mongo)
  python tools/bigquery_import.py --project MY_SANDBOX --list-dates            # newest partitions
  python tools/bigquery_import.py --project MY_SANDBOX --crawl-date 2026-06-01 # byte estimate (free)
  python tools/bigquery_import.py --project MY_SANDBOX --crawl-date 2026-06-01 --sample 25  # preview
  MONGO_URI="mongodb+srv://..." python tools/bigquery_import.py \
      --project MY_SANDBOX --crawl-date 2026-06-01 --execute                   # upsert Mongo

The SQL is a validated STARTING POINT -- HTTP Archive's schema + URL shapes evolve, so run
--list-dates and --sample and sanity-check before --execute; tune the regexes if captures look off.
"""
import argparse
import os
import sys
import time
from datetime import datetime, timezone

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
SQL_WORKDAY = r"""
WITH wd_req AS (
  SELECT
    page AS req_page,
    REGEXP_EXTRACT(url, r'^https?://([^/]+\.myworkdayjobs\.com)') AS host,
    REGEXP_EXTRACT(url, r'^https?://([^.]+)\.(?:wd[0-9]+\.)?myworkdayjobs\.com') AS tenant,
    REGEXP_EXTRACT(url, r'^https?://[^/]+/(?:[a-z]{2}-[A-Za-z]{2,4}/)?([^/?#]+)') AS site
  FROM `httparchive.crawl.requests`
  WHERE date = @crawl_date AND client = 'desktop' AND url LIKE '%.myworkdayjobs.com/%'
)
SELECT LOWER(host) AS host, LOWER(tenant) AS tenant, site,
       ANY_VALUE(req_page) AS example_page, MIN(p.rank) AS rank
FROM wd_req r
LEFT JOIN `httparchive.crawl.pages` p ON p.date = @crawl_date AND p.client = 'desktop' AND p.page = r.req_page
WHERE host IS NOT NULL AND tenant IS NOT NULL AND site IS NOT NULL
  AND tenant NOT LIKE 'wd%'
  AND LOWER(site) NOT IN ('wday','js','css','images','img','assets','static','fonts',
                          'favicon.ico','api','robots.txt','sitemap.xml')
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


def main():
    ap = argparse.ArgumentParser(description="BigQuery HTTP Archive -> Mongo ats_boards + workday_boards")
    ap.add_argument("--project", default=os.getenv("GOOGLE_CLOUD_PROJECT"), help="BigQuery Sandbox project id")
    ap.add_argument("--crawl-date", help="crawl partition, e.g. 2026-06-01 (see --list-dates)")
    ap.add_argument("--list-dates", action="store_true", help="print recent crawl partitions and exit")
    ap.add_argument("--only", choices=["ats", "workday", "all"], default="all")
    ap.add_argument("--max-gb", type=float, default=500.0, help="per-query maximum_bytes_billed cap (GB)")
    ap.add_argument("--sample", type=int, default=0, metavar="N", help="run queries, print N rows, write NOTHING")
    ap.add_argument("--execute", action="store_true", help="run for real and UPSERT into Mongo")
    ap.add_argument("--mongo-uri", default=os.getenv("MONGO_URI"))
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    args = ap.parse_args()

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
            sys.exit("ERROR: --mongo-uri (or MONGO_URI) required for --execute.")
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
