import os, sys, time
os.environ.setdefault("DEVELOPMENT_MODE", "1")
os.environ.setdefault("DB_NAME", "pigeon_location_test")
os.environ.setdefault("REGISTRY_DB_PATH", "tests/manual_tests/location_test_registry.db")
sys.path.insert(0, ".")

db_path = "tests/manual_tests/location_test_registry.db"
if os.path.exists(db_path):
    os.remove(db_path)

from src.registry import db as rdb, boards as registry
rdb.reset()
rdb.connect()

# Bootstrap
from src.sources.ats import _boards_col
from src.registry.boards import bootstrap_from_mongo
n = bootstrap_from_mongo("ats", _boards_col())
print(f"Bootstrapped {n} boards. Total: {registry.count_boards('ats')}")

# Force due
now = int(time.time())
conn = rdb.connect()
conn.execute("UPDATE ats_boards SET next_poll_at=? WHERE is_active=1", (now + 30 * 86400,))
ids = [r[0] for r in conn.execute(
    "SELECT id FROM ats_boards WHERE has_india=1 AND is_active=1 LIMIT 30").fetchall()]
conn.executemany("UPDATE ats_boards SET next_poll_at=? WHERE id=?", [(now - 1, i) for i in ids])
conn.commit()
print(f"Forced {len(ids)} boards due now")

# Check due
due = registry.get_due_boards("ats", limit=30)
print(f"get_due_boards returned {len(due)} boards")
if due:
    print(f"  First: id={due[0]['id']}, slug={due[0]['slug']}, ats={due[0]['ats']}")
else:
    # Debug: check directly
    r = conn.execute("SELECT COUNT(*) FROM ats_boards WHERE is_active=1 AND next_poll_at<=?", (now,)).fetchone()
    print(f"  Direct query: {r[0]} due boards")
    r2 = conn.execute("SELECT COUNT(*) FROM ats_boards WHERE is_active=1").fetchone()
    print(f"  Active boards: {r2[0]}")
    r3 = conn.execute("SELECT COUNT(*) FROM ats_boards").fetchone()
    print(f"  Total boards: {r3[0]}")
