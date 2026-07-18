"""Fetch real jobs from ATS adapters, capture ALL location strings,
and test them against is_india() to find real-world gaps.

Usage: python tests/manual_tests/test_location_filter_real.py [N_BOARDS]
"""
import os, sys, time, json
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DEVELOPMENT_MODE", "1")
os.environ.setdefault("DB_NAME", "pigeon_location_test")
os.environ.setdefault("REGISTRY_DB_PATH", "tests/manual_tests/location_test_registry.db")

# Clean old test DB
db_path = "tests/manual_tests/location_test_registry.db"
if os.path.exists(db_path):
    os.remove(db_path)

from src.registry import db as rdb, boards as registry
rdb.reset()
rdb.connect()

N = int(sys.argv[1]) if len(sys.argv) > 1 else 30

# Bootstrap from Mongo
from src.sources.ats import _boards_col
from src.registry.boards import bootstrap_from_mongo
n = bootstrap_from_mongo("ats", _boards_col())
print(f"[OK] Bootstrapped {n} boards. Total ATS: {registry.count_boards('ats')}")

# Force N boards due NOW
now = int(time.time())
conn = rdb.connect()
conn.execute("UPDATE ats_boards SET next_poll_at=? WHERE is_active=1", (now + 30 * 86400,))
ids = [r[0] for r in conn.execute(
    "SELECT id FROM ats_boards WHERE has_india=1 AND is_active=1 LIMIT ?", (N,)).fetchall()]
conn.executemany("UPDATE ats_boards SET next_poll_at=? WHERE id=?", [(now - 1, i) for i in ids])
conn.commit()
print(f"[OK] Forced {len(ids)} boards due now")

# Verify due boards exist
due_check = registry.get_due_boards("ats", limit=N)
print(f"[OK] get_due_boards confirms {len(due_check)} due boards")

# Now fetch and collect locations
from src.pipeline.categorize import is_india, classify_category
from src.pipeline.normalize import normalize_location
from src.sources.ats import FETCHERS

print(f"\n[1/3] Fetching real jobs from {len(due_check)} ATS boards...")
all_locs = []
for b in due_check:
    board_id = b.get("id", "")
    code = board_id.split(":", 1)[0]
    fetcher = FETCHERS.get(code)
    if not fetcher:
        print(f"  SKIP {board_id}: no fetcher for code={code}")
        continue
    slug = b.get("slug", "")
    try:
        res = fetcher(slug)
    except Exception as e:
        print(f"  FAIL {board_id}: {e}")
        continue
    if not res:
        print(f"  EMPTY {board_id}")
        continue
    company, jobs, new_etag = res if len(res) == 3 else (*res, None)
    for j in jobs:
        loc = (j.get("location") or "").strip()
        title = (j.get("title") or "").strip()
        all_locs.append({
            "company": company or b.get("company_name", ""),
            "title": title,
            "location": loc,
            "source": code,
            "board": board_id,
            "is_india": is_india(loc),
            "normalized": normalize_location(loc),
            "is_tech": classify_category(title) is not None,
        })
    print(f"  OK {board_id}: {len(jobs)} jobs")
    time.sleep(0.15)

print(f"\n[2/3] Total jobs collected: {len(all_locs)}")
if not all_locs:
    print("  No jobs collected. Exiting.")
    sys.exit(0)

# ---- Analysis ----
print(f"\n{'='*80}")
print(f"  LOCATION FILTER ANALYSIS - {len(all_locs)} real jobs")
print(f"{'='*80}")

passed = [j for j in all_locs if j["is_india"]]
failed = [j for j in all_locs if not j["is_india"]]
print(f"\n  is_india() PASS: {len(passed)} ({len(passed)/len(all_locs)*100:.1f}%)")
print(f"  is_india() FAIL: {len(failed)} ({len(failed)/len(all_locs)*100:.1f}%)")

# All location formats
print(f"\n  --- All location formats (top 50) ---")
loc_counter = Counter(j["location"] for j in all_locs)
for loc, count in loc_counter.most_common(50):
    is_in = any(j["is_india"] for j in all_locs if j["location"] == loc)
    marker = "PASS" if is_in else "FAIL"
    print(f"  [{marker}] {count:>4}x  \"{loc}\"")

# FAILED locations
if failed:
    print(f"\n  --- FAILED locations (these India jobs are being DROPPED) ---")
    fail_counter = Counter(j["location"] for j in failed)
    for loc, count in fail_counter.most_common(50):
        print(f"  {count:>4}x  \"{loc}\"")

# Remote/WFH
print(f"\n  --- Remote/WFH variants ---")
remote_jobs = [j for j in all_locs if any(w in j["location"].lower() for w in ["remote", "wfh", "work from home", "anywhere"])]
for j in remote_jobs[:30]:
    marker = "PASS" if j["is_india"] else "FAIL"
    print(f"  [{marker}] \"{j['location']}\"  ({j['company']} / {j['title'][:50]})")

# Normalized locations
print(f"\n  --- Normalized locations (top 30) ---")
norm_counter = Counter(j["normalized"] for j in all_locs)
for norm, count in norm_counter.most_common(30):
    print(f"  {count:>4}x  \"{norm}\"")

# Save full report
report_path = "tests/manual_tests/location_filter_report.json"
with open(report_path, "w") as f:
    json.dump(all_locs, f, indent=2)
print(f"\n  Full report saved to: {report_path}")

print(f"\nDone.")
