"""Fast-tracked END-TO-END dev harness (one shot, no scheduler wait).

Runs the SELECTED source(s) through the REAL production path -- fetch -> pipeline
(normalize / scam / malformed-guard / dedup / write / bounded role evidence) -> deliver -> the
LIVE bot (which asynchronously matches your subscribed user and sends to Telegram). Flip the RUN toggles
below (or pass sources on the CLI) to run only the source you're working on.

Why this exists: running the whole app normally makes you wait on the 30-min source tick,
the 3-min embed sweep and the 15-min delivery loop. This harness forces everything to run
ONCE, immediately, so you can watch the full chain end to end while testing a source/fix.

Prereqs
-------
* Feed dev env: DEVELOPMENT_MODE=1 -> dev Mongo (cluster0.hwcwqtq / content_pipeline),
  which the bot's dev env ALSO points at (so the shared `jobs` collection lines up).
* The BOT must already be running SEPARATELY in dev mode (it receives deliveries + sends
  Telegram). In a second terminal:
      cd ../bot && DEVELOPMENT_MODE=1 ./.venv/Scripts/python.exe main.py
  The harness pings {BOT_SERVICE_URL}/health first and ABORTS if the bot isn't up.
* You are subscribed to the dev Telegram bot with a current, versioned role profile,
  calibration, location policy, job-type preferences, and experience chosen. A legacy or
  role-less test user is intentionally held inactive by the matching-readiness contract.

Run FROM the feed/ dir (so `src` imports and data/registry.db resolve):
    ./.venv/Scripts/python.exe tests/manual_tests/dev_run_once.py [sources] [boards]
  e.g.  dev_run_once.py                 # use the RUN dict below
        dev_run_once.py ats             # ATS only
        dev_run_once.py ats,workday 40  # ATS + Workday, 40 boards per kind/source
"""
import os
import sys
import time

# ============================== CONFIG (flip these) ==============================
# Which sources to run this session. ATS, Workday, Niche and JobSpy are hardened (per-item
# crash guard + empty-vs-unreachable health verdicts). The headed-browser ones are still
# WORK-IN-PROGRESS and need the same treatment -- leave them False until each is finished.
RUN = {
    "ats":       True,    # enabled for E2E test - 50 boards
    "workday":   False,
    "jobspy":    True,    # enabled for E2E test - few queries (naukri only)
    "niche":     True,    # enabled for E2E test
    "wellfound": False,   # WIP - headed browser, not finished
}
BOARDS_PER_SOURCE   = 5      # registry sources: India boards to force-due (ATS = N per kind)
WORKDAY_PROD_CATALOG = os.getenv("DEV_WORKDAY_PROD_CATALOG", "0") == "1"
WORKDAY_START_BATCH = int(os.getenv("DEV_WORKDAY_START_BATCH", "1"))
# A full production board catalog is useful for breadth validation, but fetching up to 50
# listing pages and then every JD on every one of 76 boards can turn a manual smoke test into
# an hours-long deep crawl.  This is deliberately a harness-only override: production keeps its
# configured depth, while a catalog-wide comparator can sample every board shallowly.
WORKDAY_PAGES = int(os.getenv("DEV_WORKDAY_PAGES", "50"))

# --- Niche: it is QUEUE-backed, so one tick deliberately drains only a few listing pages.
# For an end-to-end run we want full coverage in one shot, so the harness loops the tick until
# the queue is empty. Page discovery GROWS that queue as full slates are found (page 1 of a
# slug spawns page 2, and so on), so the target count climbs during the run before it settles.
NICHE_DRAIN_ALL     = False  # single tick only for quick E2E delivery test
NICHE_PER_TICK      = int(os.getenv("DEV_NICHE_PER_TICK", "25"))
                             # targets per tick (prod default is 8; bigger just finishes sooner)
NICHE_DETAIL_TICK   = int(os.getenv("DEV_NICHE_DETAIL_TICK", "25"))
                             # Cutshort detail GETs per tick -- without these its jobs stay
                             # unresolved and are never emitted (its listing carries no date)
NICHE_MAX_TICKS     = 400    # safety rail on the drain loop
# The seen-URL cache is DURABLE, which is the whole point of it -- so a second harness run
# would correctly find nothing new and deliver nothing. Clear it so each E2E run starts cold.
NICHE_RESET_CACHE   = os.getenv("DEV_RESET_CACHES", "0") == "1"

# --- JobSpy: also QUEUE-backed, but a full sweep is ~1,000 targets x seconds each, so it is NOT
# drained. It runs a fixed number of ticks with a bigger budget, which is enough to prove the
# chain end to end and to sample every site.
JOBSPY_TICKS        = int(os.getenv("DEV_JOBSPY_TICKS", "2"))
                             # override only for deliberate multi-tick coverage validation
JOBSPY_PER_TICK     = 3      # non-proxied (indeed) targets per tick
JOBSPY_PROXIED_TICK = 4      # linkedin + naukri targets per tick
JOBSPY_HOURS        = 72     # widen the recency filter (prod is 6h) so a dev run finds rows
# Rows per query is deliberately NOT a knob here: it is per-site (js.RESULTS_PER_QUERY), because
# depth is free on Indeed while LinkedIn pays a request per page AND a request per job whose
# title left the experience unknown. A single number would be wrong for both.
#
# ALLOW_DIRECT runs LinkedIn/Naukri on the plain outbound IP. Set it True only when BOTH phones
# are offline and you still want those two boards exercised -- a dev laptop on a mobile hotspot
# has a dynamic IP, so a flag there costs nothing. Leave it False whenever a proxy is up, so the
# run tests the path production actually uses. Never set it on the server: that IP is fixed.
JOBSPY_ALLOW_DIRECT = False
JOBSPY_RESET_CACHE  = os.getenv("DEV_RESET_CACHES", "0") == "1"
# Restrict the run to some boards. Three at once is hard to read when only one is being worked
# on, and Indeed needs no proxy so it can be finished independently of the phones.
# None = all of them. e.g. ["indeed"]
JOBSPY_ONLY_SITES   = None      # all sites: indeed needs no phone, naukri/linkedin do
# Delivery is explicit opt-in. A source validation run should never send Telegram messages just
# because the operator forgot an opt-out variable. Set DEV_DELIVER=1 only for the final E2E pass.
DELIVER             = os.getenv("DEV_DELIVER", "0") == "1"
DELIVER_LIMIT       = int(os.getenv("DEV_DELIVER_LIMIT", "15"))
# Harness transport bound only: it limits how many source payloads this manual command submits.
# It is not a matcher or per-user notification limit. Every relevant/applicable user for every
# submitted job is evaluated, and production's ordinary delivery worker has no such test bound.
# The delivery gate for this run, in hours. NOT a "make everything eligible" knob -- it decides
# WHICH jobs get the DELIVER_LIMIT slots, and getting it wrong silently tests nothing.
#
# `deliver_pending` sorts published_time ASCENDING (oldest first, so jobs about to age past the
# cutoff are not starved) and then caps at DELIVER_LIMIT. At the old 720h setting there were
# 4,344 deliverable jobs and the 10 slots always went to the OLDEST -- the internshala/cutshort
# backlog. A source you just fetched is the FRESHEST thing in the database, so it is last in
# that queue and never delivered at all. Measured 2026-08-07: three "delivered=10, failed=0"
# runs in a row, zero LinkedIn jobs among them.
#
# 6h matches JOBSPY_HOURS_OLD, so only jobs this run actually just found are eligible.
DEV_FRESHNESS_HOURS = 6
RESET_DELIVERED     = os.getenv("DEV_RESET_DELIVERED", "0") == "1"
# ATS: force N boards for EACH of these platform kinds, so every fetcher is exercised --
# incl. Keka ('ke'), the source behind the job_type=2 bug. Set to None to force N TOTAL.
ATS_KINDS = ["gh", "lv", "wk", "as", "sr", "bz", "zr", "ke", "gt", "zp"]
# ================================================================================

# --- CLI override: dev_run_once.py <sources csv> <boards> (both optional) ---
_args = list(sys.argv[1:])
if _args and not _args[0].isdigit():
    picked = {s.strip() for s in _args[0].split(",") if s.strip()}
    unknown = picked - set(RUN)
    if unknown:
        print(f"Unknown source(s): {sorted(unknown)}. Valid: {sorted(RUN)}")
        sys.exit(1)
    RUN = {k: (k in picked) for k in RUN}
    _args = _args[1:]
if _args and _args[0].isdigit():
    BOARDS_PER_SOURCE = int(_args[0])

SELECTED = [k for k, v in RUN.items() if v]
if not SELECTED:
    print("No sources selected. Set one True in RUN, or pass e.g. `ats` on the CLI.")
    sys.exit(1)

# --- SWITCHES are env, and must be set BEFORE importing Config (it reads env at import) ---
# Refuse an explicitly non-dev process before any database/client import. ``setdefault`` was not
# enough: DEVELOPMENT_MODE=0 survived it and could make this mutation-heavy harness read prod
# credentials from the environment.
if os.getenv("DEVELOPMENT_MODE") not in (None, "1"):
    print("Refusing to run: dev_run_once.py requires DEVELOPMENT_MODE=1.")
    sys.exit(2)
os.environ["DEVELOPMENT_MODE"] = "1"
os.environ["DELIVERY_ENABLED"] = "1" if DELIVER else "0"
_ENABLE_FLAG = {"ats": "ATS_INGESTER_ENABLED", "workday": "WORKDAY_ENABLED",
                "jobspy": "JOBSPY_ENABLED", "niche": "NICHE_ENABLED",
                "wellfound": "WELLFOUND_ENABLED"}
_DELIVER_FLAG = {"ats": "ATS_DELIVER", "workday": "WORKDAY_DELIVER",
                 "jobspy": "JOBSPY_DELIVER", "niche": "NICHE_DELIVER",
                 "wellfound": "WELLFOUND_DELIVER"}
for _name in SELECTED:
    os.environ[_ENABLE_FLAG[_name]] = "1"     # enable the source
    # In ingest-only mode, also mark new documents non-deliverable so a later worker cannot push
    # this experimental batch merely because the global switch is turned on afterwards.
    os.environ[_DELIVER_FLAG[_name]] = "1" if DELIVER else "0"

# Allow running from the manual_tests folder (append the feed/ root for `src` imports).
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from datetime import datetime, timezone, timedelta
from src.config import Config

# --- TUNING values are constants, not env, so they are overridden on Config directly. This
# MUST happen before importing the orchestrator, whose SOURCES registry reads the batch sizes
# at module-import time. Setting the old env vars here would now do nothing at all. ---
Config.NICHE_MAX_TARGETS_PER_TICK = NICHE_PER_TICK
Config.NICHE_CUTSHORT_DETAIL_PER_TICK = NICHE_DETAIL_TICK
Config.WORKDAY_MAX_PAGES_PER_BOARD = WORKDAY_PAGES
Config.MAX_DELIVER_AGE_HOURS = DEV_FRESHNESS_HOURS
Config.JOBSPY_MAX_TARGETS_PER_TICK = JOBSPY_PER_TICK
Config.JOBSPY_PROXIED_PER_TICK = JOBSPY_PROXIED_TICK
Config.JOBSPY_HOURS_OLD = JOBSPY_HOURS
Config.JOBSPY_ALLOW_DIRECT = JOBSPY_ALLOW_DIRECT
# The throttle starts at half budget to find the phones' ceiling safely. A 3-tick dev run has no
# time to ramp, and here we want to exercise the full budget, so start it open.
Config.PROXY_THROTTLE_START = 1.0

from src.database.db import Database
from src.registry import boards as registry, db as rdb
from src.orchestrator import run_source, SOURCES_BY_NAME
from src.delivery.worker import deliver_pending
from src.delivery.pusher import get_pusher
from src.reporting.workday_snapshot import endpoint_batches, normalize_catalog_rows

REGISTRY_SOURCES = {"ats", "workday"}     # the rest fetch directly (no board registry)
_TABLE = {"ats": "ats_boards", "workday": "workday_boards"}


def _production_workday_snapshot():
    """Read active Workday board identities from production; never construct a prod Database.

    ``Database`` creates indexes at startup, so this deliberately uses a plain Mongo client and a
    projected ``find``.  The returned identities are copied only into the local SQLite registry;
    fetched jobs still flow to the development database selected by ``DEVELOPMENT_MODE=1``.
    """
    if DELIVER:
        raise RuntimeError("production-catalog validation requires delivery disabled")
    uri = (os.getenv("MONGO_URI") or "").strip()
    if not uri:
        raise RuntimeError("MONGO_URI is required to read the production Workday catalog")
    from pymongo import MongoClient
    client = MongoClient(uri, serverSelectionTimeoutMS=5000)
    try:
        col = client["content_pipeline"]["workday_boards"]
        docs = list(col.find(
            {"is_active": {"$ne": False}},
            {"host": 1, "tenant": 1, "site": 1, "company_name": 1, "has_india": 1},
        ))
    finally:
        client.close()
    rows = normalize_catalog_rows(docs)
    if not rows:
        raise RuntimeError("production Workday catalog is empty")
    return rows


def _run_production_workday_snapshot(db):
    """Drain one immutable production-catalog snapshot in production-sized local ticks."""
    import hashlib
    import json
    from pathlib import Path

    rows = _production_workday_snapshot()
    seeded = registry.upsert_seed("workday", rows)
    batch_size = int(SOURCES_BY_NAME["workday"].batch or 8)
    batches = endpoint_batches(rows, batch_size)
    if not 1 <= WORKDAY_START_BATCH <= len(batches):
        raise RuntimeError(
            f"DEV_WORKDAY_START_BATCH must be between 1 and {len(batches)}"
        )
    snapshot_text = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    snapshot_sha = hashlib.sha256(snapshot_text.encode("utf-8")).hexdigest()
    out = Path("temp_files/workday-production-board-snapshot-2026-09-08-test-only.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(snapshot_text, encoding="utf-8")
    print(f"[registry] workday: production snapshot rows={len(rows)}, "
          f"unique_endpoints={len({tuple((r[k] or '').lower() for k in ('host','tenant','site')) for r in rows})}, "
          f"batches={len(batches)}, sha256={snapshot_sha}")
    print(f"[registry] workday: local seed new={seeded['new']} updated={seeded['updated']}")

    conn = rdb.connect()
    now = int(time.time())
    conn.execute(f"UPDATE {_TABLE['workday']} SET next_poll_at=? WHERE is_active=1",
                 (now + 30 * 86400,))
    conn.commit()

    runs = []
    if WORKDAY_START_BATCH > 1:
        print(f"[workday snapshot] resuming at batch {WORKDAY_START_BATCH}/{len(batches)}")
    for index, batch in enumerate(batches[WORKDAY_START_BATCH - 1:], WORKDAY_START_BATCH):
        batch_now = int(time.time())
        conn.executemany(
            f"UPDATE {_TABLE['workday']} SET next_poll_at=?, etag=NULL WHERE id=?",
            [(batch_now - 1, row["id"]) for row in batch],
        )
        conn.commit()
        print(f"[workday snapshot] batch {index}/{len(batches)}: {len(batch)} catalog row(s)")
        stats = run_source(SOURCES_BY_NAME["workday"], db=db)
        if stats:
            runs.append(stats)
        remaining = registry.count_due_boards("workday")
        if remaining:
            raise RuntimeError(
                f"Workday snapshot batch {index} left {remaining} selected row(s) due"
            )
    return runs


def _bot_alive(url, timeout=5):
    """Confirm the thing answering is OUR bot, not just *something* serving /health.

    A plain 200 on /health is not proof of identity. An unrelated FastAPI app (a different
    project bound to the same port) answered /health with 200 while every job-alert POST
    came back 404 -- the harness reported 'bot is alive OK' and then failed 10/10 deliveries.
    So also require the job-alert route to exist in the OpenAPI schema.
    """
    import json
    import urllib.request
    base = url.rstrip("/")
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=timeout) as r:
            if getattr(r, "status", r.getcode()) != 200:
                return False
    except Exception:
        return False
    try:
        with urllib.request.urlopen(f"{base}/openapi.json", timeout=timeout) as r:
            paths = json.loads(r.read().decode("utf-8", "replace")).get("paths") or {}
        if "/api/v1/job-alert" not in paths:
            print(f"[preflight] something IS serving {base} but it is NOT the pigeon bot -- "
                  f"/api/v1/job-alert is missing from its {len(paths)} routes.")
            return False
    except Exception:
        pass      # no schema exposed -> fall back to the /health result rather than blocking
    return True


def _force_due_registry(name, n, kinds=None):
    """Bootstrap the registry from Mongo, then force N India boards `due now` (clear etags),
    bypassing the 3-24h backoff so this run fetches them immediately. Returns forced count."""
    from src.sources.ats import _boards_col
    from src.sources.workday import _wd_col
    table = _TABLE[name]
    col = _boards_col() if name == "ats" else _wd_col()
    new = registry.bootstrap_from_mongo(name, col)
    conn = rdb.connect()
    india = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE has_india=1").fetchone()[0]
    total = registry.count_boards(name)
    print(f"[registry] {name}: bootstrapped {new} new; total={total}, has_india={india}")
    if total == 0:
        print(f"[registry] {name}: catalog empty -- skipping (seed it via BigQuery import first)")
        return 0
    now = int(time.time())
    conn.execute(f"UPDATE {table} SET next_poll_at=? WHERE is_active=1", (now + 30 * 86400,))

    def _pick(n, like=None):
        """Proven-India boards first, then top up with NEVER-CHECKED ones.

        has_india only becomes 1 after a run finds an India job, and a freshly imported
        board is inserted with has_india=False -- so a has_india=1-only filter silently
        skips every board you just imported, which is exactly the set you want to test.
        (Prod is unaffected: get_due_boards filters on is_active + next_poll_at only.)
        """
        args = ([like] if like else [])
        clause = "AND id LIKE ?" if like else ""
        got = [r[0] for r in conn.execute(
            f"SELECT id FROM {table} WHERE has_india=1 AND is_active=1 {clause} LIMIT ?",
            (*args, n)).fetchall()]
        if len(got) < n:
            got += [r[0] for r in conn.execute(
                f"SELECT id FROM {table} WHERE has_india=0 AND is_active=1 "
                f"AND last_checked_at IS NULL {clause} LIMIT ?",
                (*args, n - len(got))).fetchall()]
        return got

    if kinds:   # ATS: N per platform kind so every fetcher (incl. Keka) is exercised
        ids = [i for k in kinds for i in _pick(n, f"{k}:%")]
    else:
        ids = _pick(n)
    conn.executemany(f"UPDATE {table} SET next_poll_at=?, etag=NULL WHERE id=?",
                     [(now - 1, i) for i in ids])
    conn.commit()
    print(f"[registry] {name}: forced {len(ids)} India board(s) due now"
          + (f" across kinds {kinds}" if kinds else ""))
    return len(ids)


def _force_due_niche():
    """Seed the listing queue, clear the cold-start spread, and optionally reset the cache.

    Seeding is INSERT OR IGNORE, so this is safe on a warm queue. Two harness-only deviations
    from prod: every target is forced due at once (prod spreads them over LISTING_SEED_WINDOW_S
    so a cold start trickles), and the seen-URL cache is wiped so the run actually produces
    jobs -- that cache is durable by design, so a second run would otherwise correctly find
    nothing new and deliver nothing.
    """
    from src.registry import listings
    from src.sources import niche as ns
    specs = ns.seed_specs()
    seeded = listings.seed_targets(specs)
    retired = listings.retire_unlisted_targets(specs)
    if retired:
        print(f"[niche] retired {retired} target(s) whose slug left the seed list")
    conn = rdb.connect()
    niche_sources = tuple(ns.SRC_DOMAIN)
    placeholders = ",".join("?" * len(niche_sources))
    if NICHE_RESET_CACHE:
        wiped = conn.execute(
            f"DELETE FROM seen_listings WHERE source IN ({placeholders})", niche_sources,
        ).rowcount
        conn.execute(
            "UPDATE listing_targets SET rows_seen=0, new_rows=0, total_new=0, visits=0 "
            f"WHERE source IN ({placeholders})", niche_sources,
        )
        print(f"[niche] cleared {wiped} seen-URL cache row(s) so this run starts cold")
    # Only the ACTIVE targets are forced due. Setting is_active=1 across the board would undo
    # the retirement that just ran (bringing every dropped slug's pages back) and would also
    # resurrect pages already proven to be past the end of their listing.
    conn.execute(
        f"UPDATE listing_targets SET next_poll_at=0 WHERE is_active=1 "
        f"AND source IN ({placeholders})", niche_sources,
    )
    conn.commit()
    total = sum(listings.count_targets(source=name) for name in niche_sources)
    print(f"[niche] queue: seeded {seeded} new, {total} target(s) total, all forced due now")
    return total


def _force_due_jobspy():
    """Seed the JobSpy listing queue and force every target due.

    Same shape as the niche seeding, with one deliberate difference: the queue is NOT drained.
    A full sweep is ~1,000 targets at seconds apiece, which is hours of work, and the point of an
    E2E run is to prove the chain rather than to sweep the matrix.
    """
    from src.registry import listings
    from src.sources import jobspy as js
    if JOBSPY_ONLY_SITES:
        js.DEFAULT_SITES = list(JOBSPY_ONLY_SITES)
        # Retire the other boards' targets, or they stay in the queue from an earlier run and
        # a "indeed only" run still spends its budget trying to reach them.
        conn = rdb.connect()
        off = conn.execute(
            "UPDATE listing_targets SET is_active=0 WHERE source='jobspy' AND kind NOT IN "
            f"({','.join('?' * len(JOBSPY_ONLY_SITES))})", tuple(JOBSPY_ONLY_SITES)).rowcount
        conn.commit()
        print(f"[jobspy] restricted to {JOBSPY_ONLY_SITES}; deactivated {off} other target(s)")
    specs = js.seed_specs()
    seeded = listings.seed_targets(specs)
    conn = rdb.connect()
    if JOBSPY_RESET_CACHE:
        wiped = conn.execute("DELETE FROM seen_listings WHERE source='jobspy'").rowcount
        conn.execute("UPDATE listing_targets SET rows_seen=0, new_rows=0, total_new=0, visits=0 "
                     "WHERE source='jobspy'")
        print(f"[jobspy] cleared {wiped} seen-URL cache row(s) so this run starts cold")
    # Interleave the sites. get_due_targets orders by next_poll_at, and the seed inserts EVERY
    # Indeed target before the first LinkedIn one -- so forcing every row to 0 leaves the tie
    # broken by insertion order, _claim's over-fetch window sees nothing but Indeed, and a short
    # run would report LinkedIn and Naukri as "not due" rather than as tested. Ranking each site
    # separately (1st indeed, 1st linkedin, 1st naukri, 2nd indeed, ...) samples all three.
    # Country-wide targets first, and established tech residuals before cross-domain probes.
    # Ordering by id alone starts at whichever alphabetic probe happens to lead (currently
    # account-manager/auditor) and cannot collect the backend/full-stack evidence this deliberate
    # tech-first validation run needs. Production remains paced by next_poll_at and is untouched.
    rows = conn.execute(
        "SELECT id, kind, slug FROM listing_targets WHERE source='jobspy' AND is_active=1 "
        "ORDER BY CASE WHEN slug LIKE '%|India' THEN 0 ELSE 1 END, "
        "CASE WHEN COALESCE(target_state,'established')='probe' THEN 1 ELSE 0 END, id"
    ).fetchall()
    by_site, ranked = {}, {}
    for tid, kind, _slug in rows:
        ranked[tid] = by_site[kind] = by_site.get(kind, 0) + 1
    conn.executemany("UPDATE listing_targets SET next_poll_at=? WHERE id=?",
                     [(rank, tid) for tid, rank in ranked.items()])
    conn.commit()
    print(f"[jobspy] queue: seeded {seeded} new, {sum(by_site.values())} target(s) "
          f"forced due now -- {by_site}")
    return sum(by_site.values())


def _run_jobspy(db):
    """A fixed number of real ticks. Each is a full run_source call, so the proxy pool, the
    throttle, the commit hook and the tier updates all go through the production path."""
    from src.registry import listings
    from src.sources.proxy_pool import get_pool, get_throttle
    spec = SOURCES_BY_NAME["jobspy"]
    pool = get_pool()
    print(f"[jobspy] proxies configured={len(pool)}  allow_direct={JOBSPY_ALLOW_DIRECT}")
    all_stats = []
    for tick in range(1, JOBSPY_TICKS + 1):
        if not listings.get_due_targets(1, source="jobspy"):
            print(f"[jobspy] queue empty after {tick - 1} tick(s)")
            break
        t0 = time.time()
        stats = run_source(spec, db=db)
        if stats:
            all_stats.append(stats)
        print(f"  [jobspy tick {tick}] {int((time.time()-t0)*1000):>6}ms  "
              f"fetched={(stats or {}).get('fetched', 0)} "
              f"written={(stats or {}).get('written', 0)}  "
              f"throttle={get_throttle().stats()}")
    print(f"[jobspy] proxy health: {pool.stats()}")
    return all_stats


def _drain_niche(db):
    """Run the niche tick until the queue is empty -- 'all the pages' in one shot.

    Returns the accumulated stats dicts. Each iteration is a REAL run_source call, so the
    ingest, the commit hook and the tier updates all go through the production path.
    """
    from src.registry import listings
    from src.sources.niche import SRC_DOMAIN
    spec = SOURCES_BY_NAME["niche"]
    niche_sources = list(SRC_DOMAIN)
    all_stats, ticks = [], 0
    while ticks < NICHE_MAX_TICKS:
        if not listings.get_due_targets(1, source=niche_sources):
            break
        ticks += 1
        stats = run_source(spec, db=db)
        if stats:
            all_stats.append(stats)
        if ticks % 5 == 0 or not stats:
            pending = listings.count_targets(active_only=True)
            due = len(listings.get_due_targets(NICHE_MAX_TICKS, source=niche_sources))
            seen = listings.seen_stats()
            print(f"  [niche tick {ticks:3}] due={due:4} active={pending:4} "
                  f"cached={seen['total']:5} unresolved={seen['unresolved']:4} "
                  f"written_so_far={sum(s.get('written', 0) or 0 for s in all_stats)}")
        if not NICHE_DRAIN_ALL:
            break
    if ticks >= NICHE_MAX_TICKS:
        print(f"[niche] stopped at the {NICHE_MAX_TICKS}-tick rail (queue not fully drained)")
    print(f"[niche] drained in {ticks} tick(s); tiers={listings.tier_counts()}")
    return all_stats


def main():
    print("=" * 64)

    if not DELIVER:
        print("[safety] delivery disabled (set DEV_DELIVER=1 for the final Telegram E2E pass)")
    if NICHE_RESET_CACHE or JOBSPY_RESET_CACHE:
        print("[safety] DEV_RESET_CACHES=1: local dev seen-cache reset is enabled")
    if RESET_DELIVERED:
        print("[safety] DEV_RESET_DELIVERED=1: fresh dev jobs may be sent again")
    if WORKDAY_PROD_CATALOG:
        print("[safety] production Workday catalog is READ-ONLY; jobs write to dev; delivery off")
    print(f"DEV E2E harness | sources={SELECTED} | boards/kind={BOARDS_PER_SOURCE} | "
          f"matcher=hosted deliver={DELIVER} workday_pages={WORKDAY_PAGES}")
    print("=" * 64)

    db = Database()

    # Start the pusher background thread so inline pushes from pipeline.ingest actually reach
    # the bot. In prod this is started in main.py; the harness must do it explicitly.
    if DELIVER:
        get_pusher().start()
        print("[pusher] delivery push thread started")

    # A prior dev failure could have OPENED a source's circuit breaker in dev Mongo; clear it
    # for the selected sources so `run_source` doesn't skip this run as 'in cooldown'.
    db.source_health.update_many(
        {"_id": {"$in": SELECTED}},
        {"$set": {"disabled_until": None, "consecutive_failures": 0}})

    # --- Pre-flight: the bot must be alive (it's run separately) ---
    if DELIVER:
        url = Config.BOT_SERVICE_URL
        if not url:
            print("[preflight] BOT_SERVICE_URL is not set -- cannot deliver. "
                  "Set it (dev -> http://localhost:8000) or set DELIVER=False.")
            sys.exit(1)
        print(f"[preflight] checking bot at {url}/health ...")
        if not _bot_alive(url):
            print("\n[preflight] BOT IS NOT ALIVE at " + url + ".")
            print("  Start it in a second terminal, then re-run this script:")
            print("    cd ../bot && DEVELOPMENT_MODE=1 ./.venv/Scripts/python.exe main.py")
            sys.exit(1)
        print("[preflight] bot is alive OK")

    # --- Run each selected source ONCE through the real pipeline ---
    funnel = {"fetched": 0, "candidates": 0, "deduped": 0, "written": 0,
              "scam": 0, "malformed": 0, "embedded": 0, "pushed": 0}
    per_experience = {}

    for name in SELECTED:
        use_prod_workday_snapshot = name == "workday" and WORKDAY_PROD_CATALOG
        if use_prod_workday_snapshot:
            if DELIVER:
                raise RuntimeError("DEV_WORKDAY_PROD_CATALOG requires DEV_DELIVER=0")
        elif name in REGISTRY_SOURCES:
            forced = _force_due_registry(name, BOARDS_PER_SOURCE,
                                         kinds=ATS_KINDS if name == "ats" else None)
            if forced == 0:
                continue
        elif name == "niche":
            _force_due_niche()
        elif name == "jobspy":
            _force_due_jobspy()
        else:
            print(f"[note] {name}: direct (non-registry) source, WIP -- running once as-is")

        print(f"\n{'=' * 64}\n[run] {name} once ...\n{'=' * 64}")
        t0 = time.time()
        # Niche is queue-backed: one tick is a bounded slice, so drain the whole queue to get
        # the equivalent of the old walk-everything run.
        if use_prod_workday_snapshot:
            runs = _run_production_workday_snapshot(db)
        elif name == "niche":
            runs = _drain_niche(db)
        elif name == "jobspy":
            runs = _run_jobspy(db)
        else:
            runs = [run_source(SOURCES_BY_NAME[name], db=db)]
        runs = [s for s in runs if s]
        ms = int((time.time() - t0) * 1000)
        if not runs:
            print(f"[run] {name}: FAILED or skipped ({ms}ms) -- see the source_run_failed log above")
            continue

        agg = {"fetched": 0, "candidates": 0, "deduped": 0, "written": 0, "embedded": 0, "pushed": 0}
        dd = {"scam": 0, "malformed": 0}
        for stats in runs:
            d = stats.get("dropped") or {}
            for k in agg:
                agg[k] += stats.get(k, 0) or 0
            for k in dd:
                dd[k] += d.get(k, 0) or 0
            for e, k in (stats.get("per_experience") or {}).items():
                per_experience[e] = per_experience.get(e, 0) + k
        for k in agg:
            funnel[k] += agg[k]
        for k in dd:
            funnel[k] += dd[k]
        print(f"[run] {name} done ({ms}ms, {len(runs)} tick(s)): fetched={agg['fetched']} "
              f"written={agg['written']} dropped={dd}")

    # --- Flush the inline pusher before the explicit deliver_pending sweep ---
    # The pusher thread drains asynchronously; give it a moment to finish sending what the
    # source ticks already queued before the harness's own sweep runs.
    inline_push = {}
    if DELIVER:
        pusher = get_pusher()
        print("[pusher] waiting for inline push queue to drain...")
        timeout = 30
        for _ in range(timeout * 2):
            if pusher.qsize() == 0:
                break
            time.sleep(0.5)
        print(f"[pusher] queue drained (remaining={pusher.qsize()})")
        pusher.stop(timeout=5)
        inline_push = pusher.stats()
        print("[pusher] outcome: "
              f"posted={inline_push['posted']} accepted={inline_push['accepted']} "
              f"matched={inline_push['matched']} enqueued={inline_push['enqueued']} "
              f"bot_failed={inline_push['bot_failed']} "
              f"not_accepted={inline_push['not_accepted']}")

    # --- Deliver to the live bot ---
    delivered = failed = considered = null_pub = old_pub = 0
    if DELIVER:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=DEV_FRESHNESS_HOURS)
        if RESET_DELIVERED:
            r = db.jobs.update_many(
                {"status": "processed", "delivered": True, "published_time": {"$gte": cutoff}},
                {"$set": {"delivered": False}})
            print(f"[deliver] reset delivered=False on {r.modified_count} fresh job(s) for re-run")
        # freshness diagnostics: jobs that CAN'T be delivered by design (the gate we found)
        null_pub = db.jobs.count_documents(
            {"status": "processed", "delivered": {"$ne": True}, "published_time": None})
        old_pub = db.jobs.count_documents(
            {"status": "processed", "delivered": {"$ne": True}, "published_time": {"$lt": cutoff}})
        res = deliver_pending(db=db, max_deliver=DELIVER_LIMIT,
                              max_age_hours=DEV_FRESHNESS_HOURS, now=now)
        considered = res.get("considered", 0)
        delivered = res.get("delivered", 0)
        failed = res.get("failed", 0)
        print(f"[deliver] considered={considered} delivered={delivered} failed={failed} "
              f"-> {Config.BOT_SERVICE_URL}  (freshness {DEV_FRESHNESS_HOURS}h, cap {DELIVER_LIMIT})")
        if null_pub or old_pub:
            print(f"[deliver] held back by design: {null_pub} with no posting date, "
                  f"{old_pub} older than {DEV_FRESHNESS_HOURS}h")

    # --- Funnel summary (feed side) ---
    print(f"\n{'#' * 64}")
    print("# END-TO-END FUNNEL (feed side)")
    print(f"{'#' * 64}")
    print(f"  sources run       : {', '.join(SELECTED)}")
    print(f"  fetched (raw)     : {funnel['fetched']}")
    print(f"  cleaned/parsed    : {funnel['candidates']}   (dropped: "
          f"scam={funnel['scam']}, malformed={funnel['malformed']})")
    print(f"  deduped (repost)  : {funnel['deduped']}")
    print(f"  written to Mongo  : {funnel['written']}")
    print("  semantic handoff  : bounded evidence (hosted matcher runs on bot)")
    if DELIVER:
        print(f"  inline bot intake : {inline_push.get('accepted', 0)} accepted / "
              f"{inline_push.get('posted', 0)} posted")
        print(f"  personalized      : {inline_push.get('matched', 0)} matched / "
              f"{inline_push.get('enqueued', 0)} enqueued")
        print(f"  retry sweep       : {delivered} accepted   "
              f"(considered {considered}, failed {failed})")
    if per_experience:
        print("  per experience    : " + ", ".join(
            f"{e}={k}" for e, k in sorted(per_experience.items(), key=lambda x: -x[1])))
    if DELIVER:
        print("\n  -> Now check your Telegram. The BOT applies its own filtering next: it")
        print("     runs the durable Groq/Voyage matcher + experience + job type + location,")
        print("     applies pushed-event dedup, and sends every relevant/applicable match.")
        print("     Watch the bot logs for async matcher completion and delivery counts.")
        print("     (that is how many of the delivered jobs actually reach your feed).")


if __name__ == "__main__":
    main()
