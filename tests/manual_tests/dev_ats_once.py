"""One-shot ATS dev run (no 30-min scheduler wait).

Populates the local SQLite registry from the dev Mongo catalog, forces N India boards due,
runs the ATS source ONCE (fetch due boards -> pipeline -> jobs), then delivers fresh processed
jobs to the bot. Throwaway dev helper (not part of the app).

Run FROM the feed/ dir (so `src` imports), e.g.:

  DEVELOPMENT_MODE=1 ATS_INGESTER_ENABLED=1 ATS_DELIVER=1 DELIVERY_ENABLED=1 \
  BOT_SERVICE_URL=http://localhost:8000 WORKER_API_KEY=<dev key> \
  ./.venv/Scripts/python.exe tests/manual_tests/dev_ats_once.py [N_BOARDS]

N_BOARDS defaults to 25. Set DELIVERY_ENABLED=0 to test ingest only (no bot needed).
"""
import os
import sys
import time

os.environ.setdefault("DEVELOPMENT_MODE", "1")

# Allow running from manual_tests folder by appending parent directory
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.config import Config
from src.database.db import Database
from src.registry import boards as registry, db as rdb
from src.sources.ats import _boards_col
from src.orchestrator import run_source, SOURCES_BY_NAME
from src.delivery.worker import deliver_pending

N = int(sys.argv[1]) if len(sys.argv) > 1 else 25

db = Database()
new = registry.bootstrap_from_mongo("ats", _boards_col())
india = rdb.connect().execute("SELECT COUNT(*) FROM ats_boards WHERE has_india=1").fetchone()[0]
print(f"[registry] bootstrapped {new} new (0 = already populated); "
      f"total ats={registry.count_boards('ats')}, has_india={india}")

# make exactly N India boards due now (push all others out) for a quick, deterministic demo
now = int(time.time())
conn = rdb.connect()
conn.execute("UPDATE ats_boards SET next_poll_at=? WHERE is_active=1", (now + 30 * 86400,))
ids = [r[0] for r in conn.execute(
    "SELECT id FROM ats_boards WHERE has_india=1 AND is_active=1 LIMIT ?", (N,)).fetchall()]
conn.executemany("UPDATE ats_boards SET next_poll_at=? WHERE id=?", [(now - 1, i) for i in ids])
conn.commit()
print(f"[demo] forced {len(ids)} India boards due now")

print(f"[ingest] running the ATS source once (ATS_DELIVER={Config.ATS_DELIVER}) ...")
stats = run_source(SOURCES_BY_NAME["ats"], db=db)
print(f"[ingest] stats: {stats}")

# embed the freshly-ingested jobs so the bot's semantic matching works (else it degrades to
# rules-only). First fastembed call loads the ONNX model (~a few seconds).
from src.pipeline.embed import embed_pending_jobs
print(f"[embed] {embed_pending_jobs(db, batch_limit=256)}")

if Config.DELIVERY_ENABLED:
    # Use the same freshness window as production (defaults to 24h)
    max_age = float(os.getenv("MAX_DELIVER_AGE_HOURS", str(Config.MAX_DELIVER_AGE_HOURS)))
    res = deliver_pending(db=db, max_age_hours=max_age)
    print(f"[delivery] {res}  -> {Config.BOT_SERVICE_URL or 'BOT_SERVICE_URL NOT SET'} "
          f"(freshness window {max_age}h)")
else:
    print("[delivery] skipped (DELIVERY_ENABLED != 1) -- jobs are in the `jobs` collection")
