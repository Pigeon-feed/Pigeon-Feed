"""One command, run monthly, that refreshes the whole ATS board catalog.

    python tools/refresh_boards.py --target prod --execute

WHAT IT DOES, AND WHY IN THIS ORDER
Each stage feeds the next. Discovery sources only ever produce CANDIDATE slugs; nothing reaches
Mongo without being probed live first, because a crawl or an archive proves a board EXISTED, and
only a probe proves it EXISTS.

  1. cc        Common Crawl index, newest crawls not yet imported.
               Cheap and broad. Blind to Lever (robots blocks CCBot) and to embedded boards.
  2. wayback   Internet Archive CDX per platform, INCLUDING the Greenhouse embed pattern
               (`/embed/job_board?for=<slug>`), which is the only archival source for boards that
               are iframed into a company's own careers page.
  3. hn        Hacker News "Who is hiring?" comments via the free Algolia API. Small, but people
               paste canonical board URLs, so it sees embedded boards too.
  4. probe     Validate every candidate from 2 and 3 against the live ATS API, then upsert.
               This is the only stage that writes new boards.
  5. recheck   Re-probe boards we ALREADY hold and retire the dead. Boards churn; a catalog that
               only grows slowly fills with poll slots that will never return a job.

WHAT IS DELIBERATELY NOT HERE
  * BigQuery / HTTP Archive -- only worth running for WORKDAY (see --workday below and the notes
    in .plan/ATS_PLATFORM_REFERENCE.md). For the slug-shaped platforms it is structurally weak.
  * Tranco / Wikidata / CC web-graph -- measured yield per hour is now poor; the tools exist
    (tools/company_candidates.py) if you want them.
  * Google dorking -- ~300 results per query, hostile to automation. Dropped.

EVERY STAGE IS RESUMABLE. Interrupt it and re-run; completed crawls, CDX pages and probed slugs
are all checkpointed, so a second run costs only what the first did not finish.
"""
import argparse
import asyncio
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
DATA = os.path.join(os.path.dirname(HERE), "data")

import ats_prober as prober            # noqa: E402
import cc_duckdb_import as cc          # noqa: E402
import mention_harvest as hn           # noqa: E402
import wayback_import as wb            # noqa: E402

ALL_STAGES = ["cc", "wayback", "hn", "probe", "recheck"]
# Platforms worth probing. `wd` is excluded from the default sweep on purpose: Workday throttles
# aggressively (~2.5 req/s, aborts within ~8k probes) and its tenants are large enterprises, so
# it wants an enterprise candidate list and its own slow run -- see --workday.
DEFAULT_PLATFORMS = ["gh", "lv", "as", "sr", "wk", "bz", "ke", "zr", "gt", "zp"]


def _p(msg):
    print(f"\n{'='*76}\n  {msg}\n{'='*76}", flush=True)


def stage_cc(args, mongo_uri):
    """Common Crawl: scan the newest crawls we have not imported yet."""
    _p(f"STAGE cc -- Common Crawl, {args.crawls} newest crawl(s)")
    try:
        recent = cc.list_crawls(args.crawls + len(cc.ALREADY_IMPORTED))
    except Exception as e:
        print(f"  SKIPPED: could not list crawls ({type(e).__name__}: {e})")
        return
    crawls = [c for c in recent if c not in cc.ALREADY_IMPORTED][:args.crawls]
    if not crawls:
        print("  nothing new to import")
        return
    print(f"  crawls: {', '.join(crawls)}")
    try:
        cc.run(crawl=None, crawls=crawls, mongo_uri=mongo_uri, db_name=args.db_name,
               platforms=DEFAULT_PLATFORMS, execute=args.execute, batch=10)
    except Exception as e:
        print(f"  cc stage FAILED: {type(e).__name__}: {e}")


def stage_wayback(args):
    """Internet Archive CDX -> candidate JSON per platform (no writes)."""
    _p("STAGE wayback -- Internet Archive CDX")
    store = wb.Store(os.path.join(DATA, "wayback.db"))
    out = {}
    for code in args.platforms:
        if code not in wb.PLATFORMS:
            continue
        try:
            slugs = wb.harvest(code, store, max_pages=args.max_pages, delay=args.delay)
            out[code] = slugs
            print(f"  [{code}] {len(slugs):,} candidate slugs", flush=True)
        except Exception as e:
            print(f"  [{code}] FAILED: {type(e).__name__}: {e}", flush=True)
    path = os.path.join(DATA, "cand_wayback.json")
    json.dump({k: v for k, v in out.items() if v}, open(path, "w"))
    print(f"  -> {path}")
    return path


def stage_hn(args):
    """Hacker News mentions -> candidate JSON (no writes)."""
    _p("STAGE hn -- Hacker News 'Who is hiring?' via Algolia")
    codes = [c for c in args.platforms if c in hn.PATTERNS]
    try:
        found = hn.harvest_hn(codes, delay=0.4)
    except Exception as e:
        print(f"  hn stage FAILED: {type(e).__name__}: {e}")
        return None
    path = os.path.join(DATA, "cand_hn.json")
    json.dump({c: sorted(v) for c, v in found.items() if v}, open(path, "w"))
    print(f"  -> {path}")
    return path


def stage_probe(args, db, candidate_files):
    """Validate candidates against the live ATS APIs, then upsert the survivors.

    The ONLY stage that adds boards. Everything upstream produces guesses; this is where a guess
    becomes a board, and where a wrong predicate would poison the catalog -- see the predicate
    notes at the top of tools/ats_prober.py.
    """
    _p("STAGE probe -- validate candidates, upsert what is live")
    pools = {}
    for path in filter(None, candidate_files):
        if not os.path.exists(path):
            continue
        data = json.load(open(path))
        for code, slugs in data.items():
            if code in args.platforms:
                pools.setdefault(code, set()).update(slugs)
    if not pools:
        print("  no candidates to probe")
        return
    ckpt = prober.Checkpoint(os.path.join(DATA, "prober_refresh.db"))
    for code in args.platforms:
        pool = sorted(pools.get(code, ()))
        if not pool:
            continue
        todo = [s for s in pool if s not in ckpt.done(code)]
        print(f"\n  [{code}] candidates={len(pool):,} new={len(todo):,}", flush=True)
        if todo:
            asyncio.run(prober.probe_platform(code, todo, ckpt, args.concurrency, 0.0))
        confirmed = ckpt.hits(code)
        print(f"  [{code}] confirmed live: {len(confirmed):,}", flush=True)
        if args.execute and db is not None and confirmed:
            print(f"  [{code}] upsert:", prober.upsert(db, code, confirmed), flush=True)


def stage_recheck(args, db):
    """Re-probe boards we already hold; retire the ones that no longer answer."""
    _p("STAGE recheck -- retire boards that have gone dead")
    ckpt = prober.Checkpoint(os.path.join(DATA, "prober_recheck.db"))
    held_all = prober.recheck_candidates(db, args.platforms)
    for code in args.platforms:
        held = set(held_all.get(code, ()))
        if not held:
            continue
        todo = [s for s in sorted(held) if s not in ckpt.done(code)]
        print(f"\n  [{code}] held={len(held):,} to-check={len(todo):,}", flush=True)
        if todo:
            asyncio.run(prober.probe_platform(code, todo, ckpt, args.concurrency, 0.0))
        verdicts = dict(ckpt.cx.execute(
            "SELECT slug, ok FROM probed WHERE platform=?", (code,)))
        dead = sorted(s for s in held if verdicts.get(s) == 0)
        unknown = sorted(s for s in held if s not in verdicts)
        print(f"  [{code}] alive={len(held)-len(dead)-len(unknown):,} dead={len(dead):,} "
              f"no-answer={len(unknown):,}", flush=True)
        # A slug that never answered is NOT evidence of death -- excluded, so a throttled
        # recheck under-reports deaths instead of inventing them.
        if args.execute and args.retire and db is not None and dead:
            from datetime import datetime, timezone
            res = db.ats_boards.update_many(
                {"_id": {"$in": [f"{code}:{s}" for s in dead]}},
                {"$set": {"is_active": False, "retired_at": datetime.now(timezone.utc),
                          "retired_reason": "monthly recheck: board no longer served"}})
            print(f"  [{code}] retired: {res.modified_count:,}", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Monthly ATS board catalog refresh")
    ap.add_argument("--stages", default="all",
                    help=f"comma list of {','.join(ALL_STAGES)} (default: all)")
    ap.add_argument("--platform", default="all", help="comma list or 'all'")
    ap.add_argument("--crawls", type=int, default=2, help="how many new CC crawls to scan")
    ap.add_argument("--max-pages", type=int, default=0, help="cap CDX pages per host (0=all)")
    ap.add_argument("--delay", type=float, default=1.0, help="CDX politeness delay")
    ap.add_argument("--concurrency", type=int, default=16)
    ap.add_argument("--retire", action="store_true",
                    help="in the recheck stage, deactivate boards that failed")
    ap.add_argument("--target", choices=["dev", "prod"], default="prod")
    ap.add_argument("--mongo-uri")
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    ap.add_argument("--execute", action="store_true", default=True,
                    help="write to Mongo (DEFAULT); use --dry-run to preview")
    ap.add_argument("--dry-run", dest="execute", action="store_false")
    args = ap.parse_args()

    prober._load_repo_env()
    args.platforms = DEFAULT_PLATFORMS if args.platform == "all" else \
        [c.strip() for c in args.platform.split(",")]
    stages = ALL_STAGES if args.stages == "all" else [s.strip() for s in args.stages.split(",")]
    bad = [s for s in stages if s not in ALL_STAGES]
    if bad:
        sys.exit(f"ERROR: unknown stage(s) {bad}. Known: {','.join(ALL_STAGES)}")

    uri = args.mongo_uri or (os.getenv("MONGO_URI_DEV") if args.target == "dev"
                             else os.getenv("MONGO_URI"))
    if args.execute and not uri:
        sys.exit(f"ERROR: no Mongo URI for --target {args.target}")
    db = None
    if uri:
        from pymongo import MongoClient
        db = MongoClient(uri)[args.db_name]

    print(f"{'='*76}\n  ATS CATALOG REFRESH   target={args.target.upper()}   "
          f"mode={'WRITE' if args.execute else 'DRY RUN'}\n"
          f"  stages: {', '.join(stages)}\n"
          f"  platforms: {','.join(args.platforms)}\n{'='*76}")
    t0 = time.time()
    before = db.ats_boards.count_documents({}) if db is not None else 0

    cand_files = []
    if "cc" in stages:
        stage_cc(args, uri)
    if "wayback" in stages:
        cand_files.append(stage_wayback(args))
    if "hn" in stages:
        cand_files.append(stage_hn(args))
    if "probe" in stages:
        stage_probe(args, db, cand_files or [os.path.join(DATA, "cand_wayback.json"),
                                             os.path.join(DATA, "cand_hn.json")])
    if "recheck" in stages:
        stage_recheck(args, db)

    if db is not None:
        after = db.ats_boards.count_documents({})
        active = db.ats_boards.count_documents({"is_active": True})
        _p(f"DONE in {(time.time()-t0)/60:.0f} min -- boards {before:,} -> {after:,} "
           f"({after-before:+,}), active {active:,}")
    else:
        _p(f"DONE in {(time.time()-t0)/60:.0f} min (dry run)")


if __name__ == "__main__":
    main()
