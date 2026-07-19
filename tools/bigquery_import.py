"""BigQuery -> Mongo ATS-board catalog import (run from your laptop; BigQuery Sandbox-safe).

WHAT IT DOES
  Discovers ATS job boards from Google's free HTTP Archive dataset and upserts them into the
  durable Mongo `ats_boards` catalog, then stamps a version doc so the running server's
  registry reconcile auto-picks-them-up (no SSH, no server touch). It stores jobs NOWHERE in
  BigQuery and reads results straight through the Python client -- no GCS bucket -- so it runs
  in a BigQuery **Sandbox** project (no billing account). Sandbox can't bill you: an
  over-budget query just fails.

  Covers the 6 globally-detectable platforms well (Greenhouse, Lever, Ashby, SmartRecruiters,
  Workable, Breezy) -- including the Lever companies Common Crawl can't see. India-native ATS
  (Keka/Zoho/greytHR/Zappyhire) are NOT reliably in HTTP Archive; those stay a separate problem.

  It does NOT geo-filter (HTTP Archive has no reliable country signal) and does NOT rank-filter
  (that would drop small Indian companies) -- it grabs every board and stores the CrUX `rank`
  as a quality signal. The India filter + the dormant tier do the real pruning downstream.

PREREQS
  pip install google-cloud-bigquery pymongo
  A Google account + a NEW GCP project WITHOUT billing (that IS Sandbox mode).
  Auth once:  gcloud auth application-default login   (or set GOOGLE_APPLICATION_CREDENTIALS)

USAGE  (dry-run is the default -- it only prints bytes, never queries for real or writes Mongo)
  # 1. find the newest crawl partition + confirm the byte cost (FREE, metadata only):
  python tools/bigquery_import.py --project MY_SANDBOX --list-dates
  python tools/bigquery_import.py --project MY_SANDBOX --crawl-date 2026-06-01

  # 2. eyeball a sample of the extracted slugs (runs the query, prints rows, writes NOTHING):
  python tools/bigquery_import.py --project MY_SANDBOX --crawl-date 2026-06-01 --sample 25

  # 3. execute for real -> upsert Mongo + stamp the version (server reconcile then syncs it):
  MONGO_URI="mongodb+srv://..." python tools/bigquery_import.py \
      --project MY_SANDBOX --crawl-date 2026-06-01 --execute

NOTE: the SQL below is a validated *starting point*. HTTP Archive's schema and the slug URL
shapes evolve -- ALWAYS run --list-dates and --sample first and sanity-check the slugs before
--execute. Tune the regexes/filters if a platform's captures look wrong.
"""
import argparse
import os
import sys
import time
from datetime import datetime, timezone

# code -> board_url template + human platform name (matches src/sources/ats.py FETCHERS keys)
BOARD_URL = {
    "gh": "https://boards.greenhouse.io/{slug}",
    "lv": "https://jobs.lever.co/{slug}",
    "as": "https://jobs.ashbyhq.com/{slug}",
    "sr": "https://careers.smartrecruiters.com/{slug}",
    "wk": "https://apply.workable.com/{slug}",
    "bz": "https://{slug}.breezy.hr",
}

# One query: extract {platform, slug} from crawl.requests (the actual ATS request URLs a
# crawled page fires), LEFT JOIN crawl.pages for the CrUX rank (quality signal). Partition-
# pruned (single date + client) -- that WHERE date=... is the biggest cost lever; keep it.
SQL = r"""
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
  WHERE date = @crawl_date
    AND client = 'desktop'
    AND (
      url LIKE '%greenhouse.io/%' OR url LIKE '%jobs.lever.co/%'
      OR url LIKE '%ashbyhq.com/%' OR url LIKE '%smartrecruiters.com/%'
      OR url LIKE '%apply.workable.com/%' OR url LIKE '%.breezy.hr%'
    )
)
SELECT
  r.ats,
  LOWER(r.slug) AS slug,
  ANY_VALUE(r.page) AS example_page,
  MIN(p.rank) AS rank            -- CrUX popularity bucket (smaller = more popular); NULL if not ranked
FROM ats_req r
LEFT JOIN `httparchive.crawl.pages` p
  ON p.date = @crawl_date AND p.client = 'desktop' AND p.page = r.page
WHERE r.ats IS NOT NULL
  AND r.slug IS NOT NULL
  AND LENGTH(r.slug) BETWEEN 2 AND 60
  -- drop obvious non-slug captures (path segments / api words that aren't company boards)
  AND LOWER(r.slug) NOT IN ('embed','api','v1','v0','job_board','job-boards','boards',
                            'www','careers','jobs','widget','accounts','posting-api','assets','static')
GROUP BY r.ats, slug
"""


def _client(project):
    from google.cloud import bigquery
    return bigquery.Client(project=project)


def list_dates(project):
    """Print the most recent available crawl partitions (metadata query -- effectively free)."""
    from google.cloud import bigquery
    client = _client(project)
    sql = ("SELECT DISTINCT date FROM `httparchive.crawl.requests` "
           "WHERE date >= DATE_SUB(CURRENT_DATE(), INTERVAL 120 DAY) ORDER BY date DESC")
    cfg = bigquery.QueryJobConfig(maximum_bytes_billed=2 * 1024**3)
    for row in client.query(sql, job_config=cfg).result():
        print("  crawl date:", row["date"])


def run_query(project, crawl_date, max_gb, dry_run):
    """Run (or dry-run) the extraction query. dry_run=True asks BigQuery for the byte
    estimate without executing. Returns the row iterator (or None on dry-run)."""
    from google.cloud import bigquery
    client = _client(project)
    cfg = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("crawl_date", "DATE", crawl_date)],
        maximum_bytes_billed=int(max_gb * 1024**3),   # hard ceiling: query fails, never a bill
        use_query_cache=True,
        dry_run=dry_run,
    )
    job = client.query(SQL, job_config=cfg)
    if dry_run:
        gb = (job.total_bytes_processed or 0) / 1024**3
        print(f"[dry-run] this query would scan ~{gb:.1f} GB "
              f"(cap {max_gb} GB; free tier is 1024 GB/month). No data read, no cost.")
        return None
    return job.result()


def rows_to_boards(rows):
    """Turn query rows into catalog-doc dicts, de-duped on (ats, slug)."""
    seen, boards = set(), []
    for r in rows:
        ats, slug = r["ats"], r["slug"]
        if not ats or not slug or ats not in BOARD_URL:
            continue
        key = f"{ats}:{slug}"
        if key in seen:
            continue
        seen.add(key)
        boards.append({"_id": key, "ats": ats, "slug": slug,
                       "board_url": BOARD_URL[ats].format(slug=slug),
                       "rank": r.get("rank"), "example_page": r.get("example_page")})
    return boards


def upsert_mongo(boards, mongo_uri, db_name):
    """Upsert boards into `ats_boards` and stamp the catalog version so the server's reconcile
    detects the change precisely. UPSERT (never delete): $setOnInsert preserves has_india /
    is_active on boards we already know -- only identity + rank are refreshed."""
    from pymongo import MongoClient, UpdateOne
    db = MongoClient(mongo_uri)[db_name]
    now = datetime.now(timezone.utc)
    ops = [UpdateOne(
        {"_id": b["_id"]},
        {"$set": {"ats": b["ats"], "slug": b["slug"], "board_url": b["board_url"],
                  "rank": b["rank"], "source": "bigquery", "updated_at": now},
         "$setOnInsert": {"has_india": False, "is_active": True, "added_at": now,
                          "total_count": 0, "india_count": 0}},
        upsert=True) for b in boards]
    res = db["ats_boards"].bulk_write(ops, ordered=False)
    db["registry_meta"].update_one(
        {"_id": "ats_boards_version"},
        {"$set": {"version": int(time.time()), "updated_at": now, "boards": len(boards)}},
        upsert=True)
    return {"upserted_new": res.upserted_count, "matched_existing": res.matched_count,
            "total": len(boards)}


def main():
    ap = argparse.ArgumentParser(description="BigQuery HTTP Archive -> Mongo ats_boards import")
    ap.add_argument("--project", default=os.getenv("GOOGLE_CLOUD_PROJECT"),
                    help="your BigQuery Sandbox GCP project id")
    ap.add_argument("--crawl-date", help="crawl partition, e.g. 2026-06-01 (see --list-dates)")
    ap.add_argument("--list-dates", action="store_true", help="print recent crawl partitions and exit")
    ap.add_argument("--max-gb", type=float, default=400.0, help="maximum_bytes_billed safety cap (GB)")
    ap.add_argument("--sample", type=int, default=0, metavar="N",
                    help="run the query and print N sample rows, but write NOTHING to Mongo")
    ap.add_argument("--execute", action="store_true", help="run for real and UPSERT into Mongo")
    ap.add_argument("--mongo-uri", default=os.getenv("MONGO_URI"), help="Mongo connection string")
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    args = ap.parse_args()

    if not args.project:
        sys.exit("ERROR: --project (or GOOGLE_CLOUD_PROJECT) is required.")
    if args.list_dates:
        list_dates(args.project)
        return
    if not args.crawl_date:
        sys.exit("ERROR: --crawl-date is required (run --list-dates to find the newest).")

    if not (args.sample or args.execute):
        run_query(args.project, args.crawl_date, args.max_gb, dry_run=True)   # default: dry-run
        print("Re-run with --sample N to preview rows, or --execute to write Mongo.")
        return

    rows = run_query(args.project, args.crawl_date, args.max_gb, dry_run=False)
    boards = rows_to_boards(rows)
    print(f"extracted {len(boards)} unique boards")
    by_ats = {}
    for b in boards:
        by_ats[b["ats"]] = by_ats.get(b["ats"], 0) + 1
    print("by platform:", by_ats)

    if args.sample:
        for b in boards[:args.sample]:
            print(f"  {b['ats']}:{b['slug']:<30} rank={b['rank']}  {b['board_url']}")
        print("(--sample: nothing written to Mongo)")
        return

    if not args.mongo_uri:
        sys.exit("ERROR: --mongo-uri (or MONGO_URI) required for --execute.")
    stats = upsert_mongo(boards, args.mongo_uri, args.db_name)
    print(f"Mongo upsert: {stats}")
    print("Done. The server's registry reconcile will pick these up on its next tick "
          "(REGISTRY_RECONCILE_H) -- no server touch needed.")


if __name__ == "__main__":
    main()
