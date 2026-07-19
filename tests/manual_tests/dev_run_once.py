"""One-shot ATS + Workday dev run (no 30-min scheduler wait).

Populates the local SQLite registry from the dev Mongo catalog, forces N India boards due,
runs the ATS + Workday sources ONCE (fetch due boards -> pipeline -> jobs), then delivers
fresh processed jobs to the bot. Throwaway dev helper (not part of the app).

Run FROM the feed/ dir (so `src` imports), e.g.:

  DEVELOPMENT_MODE=1 ATS_INGESTER_ENABLED=1 WORKDAY_ENABLED=1 DELIVERY_ENABLED=1 \
  ATS_DELIVER=1 WORKDAY_DELIVER=1 BOT_SERVICE_URL=http://localhost:8000 \
  WORKER_API_KEY=<dev key> \
  ./.venv/Scripts/python.exe tests/manual_tests/dev_ats_once.py [N_BOARDS]

N_BOARDS defaults to 25 per source. Set DELIVERY_ENABLED=0 to test ingest only (no bot).
"""
import os
import sys
import time

os.environ.setdefault("DEVELOPMENT_MODE", "1")
os.environ.setdefault("WORKDAY_ENABLED", "1")
os.environ.setdefault("WORKDAY_DELIVER", "1")
os.environ.setdefault("ATS_DELIVER", "1")

# Allow running from manual_tests folder by appending parent directory
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.config import Config
from src.database.db import Database
from src.registry import boards as registry, db as rdb
from src.sources.ats import _boards_col
from src.sources.workday import _wd_col
from src.orchestrator import run_source, SOURCES_BY_NAME
from src.delivery.worker import deliver_pending

N = int(sys.argv[1]) if len(sys.argv) > 1 else 25

db = Database()

# --- ATS boards ---
new_ats = registry.bootstrap_from_mongo("ats", _boards_col())
india_ats = rdb.connect().execute("SELECT COUNT(*) FROM ats_boards WHERE has_india=1").fetchone()[0]
print(f"[registry] ATS: bootstrapped {new_ats} new; "
      f"total={registry.count_boards('ats')}, has_india={india_ats}")

# Force exactly N India boards per ATS kind due now (push all others out for a quick demo).
# Enable all cataloged ATS kinds so the user sees Greenhouse + Lever + Workable + Ashby +
# SmartRecruiters (Breezy/Zoho/Keka are supported in code but have no seeded boards yet).
ATS_KINDS = ["gh", "lv", "wk", "as", "sr"]
now = int(time.time())
conn = rdb.connect()
conn.execute("UPDATE ats_boards SET next_poll_at=? WHERE is_active=1", (now + 30 * 86400,))
ids_ats = []
for kind in ATS_KINDS:
    kind_ids = [r[0] for r in conn.execute(
        "SELECT id FROM ats_boards WHERE has_india=1 AND is_active=1 AND id LIKE ? "
        "LIMIT ?", (f"{kind}:%", N)).fetchall()]
    ids_ats.extend(kind_ids)
# Clear ETag too, else a prior session's 304 cache makes the re-fetch return empty and
# the run ingests 0 (the prod behaviour is correct; the dev harness wants fresh data).
conn.executemany("UPDATE ats_boards SET next_poll_at=?, etag=NULL WHERE id=?", [(now - 1, i) for i in ids_ats])
conn.commit()
print(f"[demo] forced {len(ids_ats)} ATS India boards due now across kinds {ATS_KINDS}")

# --- Workday boards ---
new_wd = registry.bootstrap_from_mongo("workday", _wd_col())
india_wd = rdb.connect().execute("SELECT COUNT(*) FROM workday_boards WHERE has_india=1").fetchone()[0]
total_wd = registry.count_boards("workday")
print(f"[registry] Workday: bootstrapped {new_wd} new; "
      f"total={total_wd}, has_india={india_wd}")

if total_wd > 0:
    # Force N Workday boards due now
    conn.execute("UPDATE workday_boards SET next_poll_at=? WHERE is_active=1", (now + 30 * 86400,))
    ids_wd = [r[0] for r in conn.execute(
        "SELECT id FROM workday_boards WHERE has_india=1 AND is_active=1 LIMIT ?", (N,)).fetchall()]
    conn.executemany("UPDATE workday_boards SET next_poll_at=?, etag=NULL WHERE id=?", [(now - 1, i) for i in ids_wd])
    conn.commit()
    print(f"[demo] forced {len(ids_wd)} Workday India boards due now")
else:
    print("[demo] no Workday boards in registry -- skipping Workday run")

# --- Run ATS ---
print(f"\n{'='*60}")
print(f"[ingest] running ATS source once (ATS_DELIVER={Config.ATS_DELIVER}) ...")
print(f"{'='*60}")
t0 = time.time()
ats_stats = run_source(SOURCES_BY_NAME["ats"], db=db)
ats_ms = int((time.time() - t0) * 1000)
print(f"[ingest] ATS stats ({ats_ms}ms): {ats_stats}")

# --- Run Workday ---
if total_wd > 0:
    print(f"\n{'='*60}")
    print(f"[ingest] running Workday source once (WORKDAY_DELIVER={Config.WORKDAY_DELIVER}) ...")
    print(f"{'='*60}")
    t0 = time.time()
    wd_stats = run_source(SOURCES_BY_NAME["workday"], db=db)
    wd_ms = int((time.time() - t0) * 1000)
    print(f"[ingest] Workday stats ({wd_ms}ms): {wd_stats}")
else:
    wd_stats = None
    print("[ingest] Workday skipped (no boards)")

# --- Experience summary ---
print(f"\n{'='*60}")
print("[experience] checking experience extraction in processed jobs ...")
print(f"{'='*60}")
conn2 = rdb.connect()
jobs_coll = db.db["jobs"]
pipeline = [
    {"$match": {"status": "processed"}},
    {"$group": {
        "_id": "$experience_required",
        "count": {"$sum": 1},
        "samples": {"$push": {"title": "$title", "company": "$company"}},
    }},
    {"$sort": {"count": -1}},
]
for bucket in jobs_coll.aggregate(pipeline):
    exp = bucket["_id"] or "(none)"
    count = bucket["count"]
    samples = bucket["samples"][:2]
    sample_str = ", ".join(f"{s['title']} @ {s['company']}" for s in samples)
    sample_str = sample_str.encode("cp1252", "replace").decode("cp1252")
    print(f"  {exp:20s}  {count:4d} jobs  e.g. {sample_str}")

# --- Embed ---
from src.pipeline.embed import embed_pending_jobs
print(f"\n[embed] {embed_pending_jobs(db, batch_limit=256)}")

# --- Deliver ---
if Config.DELIVERY_ENABLED:
    max_age = float(os.getenv("MAX_DELIVER_AGE_HOURS", str(Config.MAX_DELIVER_AGE_HOURS)))
    res = deliver_pending(db=db, max_age_hours=max_age)
    print(f"[delivery] {res}  -> {Config.BOT_SERVICE_URL or 'BOT_SERVICE_URL NOT SET'} "
          f"(freshness window {max_age}h)")
else:
    print("[delivery] skipped (DELIVERY_ENABLED != 1) -- jobs are in the `jobs` collection")
