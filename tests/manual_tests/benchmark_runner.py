"""Hybrid Scheduler benchmark — 50k boards, 4-pace queues, ETag caching.

Seeds 50,000 mock ATS boards into SQLite, distributes them across 4 pace queues
(fast/medium/slow/floor), launches a mock ATS server with ETag support, and runs
AtsAdapter.fetch() to measure throughput, memory, and queue distribution.

Two phases:
  Phase 1 — Cold start: all 50k boards due NOW (worst-case thundering herd)
  Phase 2 — Warm steady-state: boards spread across 3h/6h/12h/24h intervals
"""
import os
import sys
import time
import json
import hashlib
import threading
import http.server
import socketserver
import psutil
from datetime import datetime, timezone

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ["DEVELOPMENT_MODE"] = "1"
os.environ["DB_NAME"] = "pigeon_benchmark"
os.environ["REGISTRY_DB_PATH"] = "tests/manual_tests/benchmark_registry.db"

PORT = 8089

# --- Mock ATS data ---
MOCK_GREENHOUSE_JOBS = {
    "jobs": [
        {"title": "Software Engineer - Backend (Python)", "absolute_url": "http://localhost:8089/job/gh/1",
         "updated_at": "2026-07-16T12:00:00Z", "location": {"name": "Bengaluru"}},
        {"title": "Claude Code Orchestrator", "absolute_url": "http://localhost:8089/job/gh/2",
         "updated_at": "2026-07-17T12:00:00Z", "location": {"name": "Hyderabad"}},
        {"title": "Sales Representative", "absolute_url": "http://localhost:8089/job/gh/3",
         "updated_at": "2026-07-15T12:00:00Z", "location": {"name": "Mumbai"}},
    ]
}
MOCK_GREENHOUSE_META = {"name": "Mock Company"}
MOCK_LEVER_JOBS = [
    {"text": "React Frontend Developer", "hostedUrl": "http://localhost:8089/job/lv/1",
     "createdAt": 1784260800000, "categories": {"location": "Remote", "commitment": "Full-time"}},
    {"text": "HR Generalist", "hostedUrl": "http://localhost:8089/job/lv/2",
     "createdAt": 1784174400000, "categories": {"location": "Delhi", "commitment": "Full-time"}},
]

# ETag counter — incremented every N seconds to simulate content changes
_etag_counter = 0
_etag_lock = threading.Lock()

def _current_etag():
    with _etag_lock:
        return f'"v{_etag_counter}"'


class MockATSHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        time.sleep(0.05)  # 50ms latency (reduced from 200ms — focus on scheduler, not network)
        etag = _current_etag()
        inm = self.headers.get("If-None-Match", "")

        if inm and inm == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("ETag", etag)
        self.end_headers()

        if "/greenhouse/jobs" in self.path:
            self.wfile.write(json.dumps(MOCK_GREENHOUSE_JOBS).encode("utf-8"))
        elif "/greenhouse/meta" in self.path:
            self.wfile.write(json.dumps(MOCK_GREENHOUSE_META).encode("utf-8"))
        elif "/lever" in self.path:
            self.wfile.write(json.dumps(MOCK_LEVER_JOBS).encode("utf-8"))
        else:
            self.wfile.write(json.dumps({"name": "Mock Board", "jobs": []}).encode("utf-8"))


def start_mock_server():
    class ThreadingTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        daemon_threads = True
        allow_reuse_address = True
    with ThreadingTCPServer(("", PORT), MockATSHandler) as httpd:
        httpd.serve_forever()


# --- Resource monitor ---
_stop_monitor = False
_peak_stats = {"py_rss": 0, "total_rss": 0, "threads": 0}


def monitor_loop():
    process = psutil.Process(os.getpid())
    print(f"\n{'Elapsed (s)':<12} | {'Python RSS (MB)':<16} | {'Total RSS (MB)':<16} | {'Threads':<8} | {'CPU %':<8}")
    print("-" * 75)
    start_time = time.time()
    while not _stop_monitor:
        try:
            py_rss = process.memory_info().rss / 1024 / 1024
            total_rss = py_rss
            cpu = psutil.cpu_percent()
            elapsed = round(time.time() - start_time, 1)
            threads = len(threading.enumerate())
            print(f"{elapsed:<12} | {py_rss:<16.2f} | {total_rss:<16.2f} | {threads:<8} | {cpu:<8.1f}%")
            _peak_stats["py_rss"] = max(_peak_stats["py_rss"], py_rss)
            _peak_stats["total_rss"] = max(_peak_stats["total_rss"], total_rss)
            _peak_stats["threads"] = max(_peak_stats["threads"], threads)
        except Exception:
            pass
        time.sleep(3.0)


def seed_boards(conn, count):
    """Seed `count` boards into SQLite with next_poll_at=0 (all due now)."""
    conn.execute("BEGIN TRANSACTION;")
    half = count // 2
    for i in range(half):
        conn.execute(
            "INSERT INTO ats_boards (id, ats, slug, company_name, board_url, is_active, next_poll_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"gh:mock-co-{i}", "gh", f"mock-co-{i}", f"Mock Company {i}",
             f"https://boards.greenhouse.io/mock-co-{i}", 1, 0))
    for i in range(half):
        conn.execute(
            "INSERT INTO ats_boards (id, ats, slug, company_name, board_url, is_active, next_poll_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"lv:mock-co-{i}", "lv", f"mock-co-{i}", f"Mock Company {i}",
             f"https://api.lever.co/v0/postings/mock-co-{i}", 1, 0))
    conn.commit()


def run_phase(label, adapter_limit, desc):
    """Run a single phase of the benchmark."""
    global _stop_monitor, _peak_stats, _etag_counter
    _stop_monitor = False
    _peak_stats = {"py_rss": 0, "total_rss": 0, "threads": 0}
    _etag_counter = 0  # reset ETags — all boards will need full fetch

    monitor_thread = threading.Thread(target=monitor_loop, daemon=True)
    monitor_thread.start()

    print(f"\n{'='*75}")
    print(f"  PHASE: {label}")
    print(f"  {desc}")
    print(f"{'='*75}")

    from src.adapters.ats import AtsAdapter
    from src.registry import boards as registry, db as rdb

    t0 = time.time()
    adapter = AtsAdapter(max_boards=adapter_limit)
    raw_jobs = adapter.fetch()
    duration = time.time() - t0

    _stop_monitor = True
    time.sleep(0.5)

    # Queue distribution snapshot
    conn = rdb.connect()
    queue_dist = {}
    for q in ("fast", "medium", "slow", "floor", "new"):
        cnt = conn.execute(
            "SELECT COUNT(*) FROM ats_boards WHERE poll_tier=? AND is_active=1", (q,)
        ).fetchone()[0]
        if cnt:
            queue_dist[q] = cnt
    total = sum(queue_dist.values())

    # ETag stats
    etag_count = conn.execute(
        "SELECT COUNT(*) FROM ats_boards WHERE etag IS NOT NULL"
    ).fetchone()[0]
    not_modified = conn.execute(
        "SELECT COUNT(*) FROM ats_boards WHERE last_status='not_modified'"
    ).fetchone()[0]

    boards_fetched = registry.count_boards("ats")

    print(f"\n  RESULTS:")
    print(f"  {'Duration:':<25} {duration:.2f}s")
    print(f"  {'Boards fetched:':<25} {adapter_limit}")
    print(f"  {'Raw jobs returned:':<25} {len(raw_jobs)}")
    print(f"  {'Peak Python RSS:':<25} {_peak_stats['py_rss']:.2f} MB")
    print(f"  {'Peak threads:':<25} {_peak_stats['threads']}")
    print(f"  {'Boards with ETag:':<25} {etag_count}")
    print(f"  {'304 Not Modified:':<25} {not_modified}")
    print(f"  Queue distribution:")
    for q in ("fast", "medium", "slow", "floor", "new"):
        if q in queue_dist:
            pct = (queue_dist[q] / total * 100) if total else 0
            print(f"    {q:<12} {queue_dist[q]:>6} boards ({pct:.1f}%)")
    print(f"  Throughput: {adapter_limit / duration:.0f} boards/sec")

    return {"duration": duration, "fetched": adapter_limit, "jobs": len(raw_jobs),
            "peak_rss": _peak_stats["py_rss"], "queue_dist": queue_dist,
            "etag_count": etag_count, "not_modified": not_modified}


def main():
    # Clean old DB
    db_path = "tests/manual_tests/benchmark_registry.db"
    if os.path.exists(db_path):
        os.remove(db_path)

    from src.registry import db as rdb, boards as registry
    rdb.reset()
    rdb.connect()

    # Start mock server
    server_thread = threading.Thread(target=start_mock_server, daemon=True)
    server_thread.start()
    time.sleep(1.0)

    # Monkey-patch BOTH _get_json AND _get_text_with_etag to route to mock server
    import src.sources.ats as ats_source
    original_get_json = ats_source._get_json
    original_get_text_with_etag = ats_source._get_text_with_etag

    def mock_get_json(url, timeout=20, retries=1, etag=None):
        if "greenhouse.io" in url:
            if "/jobs" in url:
                url = f"http://localhost:{PORT}/greenhouse/jobs"
            else:
                url = f"http://localhost:{PORT}/greenhouse/meta"
        elif "lever.co" in url:
            url = f"http://localhost:{PORT}/lever/jobs"
        return original_get_json(url, timeout, retries, etag=etag)

    def mock_get_text_with_etag(url, timeout=20, etag=None):
        if "greenhouse.io" in url:
            if "/jobs" in url:
                url = f"http://localhost:{PORT}/greenhouse/jobs"
            else:
                url = f"http://localhost:{PORT}/greenhouse/meta"
        elif "lever.co" in url:
            url = f"http://localhost:{PORT}/lever/jobs"
        return original_get_text_with_etag(url, timeout, etag=etag)

    ats_source._get_json = mock_get_json
    ats_source._get_text_with_etag = mock_get_text_with_etag

    # Seed 50,000 boards
    print("[benchmark] Seeding 50,000 mock ATS boards...")
    seed_boards(rdb.connect(), 50000)
    print(f"[benchmark] Seeded. Total: {registry.count_boards('ats')} boards.")

    # Phase 1: Cold start (all due at once — worst case)
    r1 = run_phase(
        "Cold Start (all 50k due NOW)",
        adapter_limit=50000,
        desc="Simulates worst-case thundering herd: all boards scheduled simultaneously."
    )

    # Phase 2: ETag re-fetch (same boards, but now ETags are set — should304)
    print(f"\n{'='*75}")
    print("  ETag caching test: re-fetch same boards (should hit304)")
    print(f"{'='*75}")
    # Reset next_poll_at so all boards are due again
    conn = rdb.connect()
    conn.execute("UPDATE ats_boards SET next_poll_at=0")
    conn.commit()

    r2 = run_phase(
        "ETag Cache Hit (304 Not Modified)",
        adapter_limit=50000,
        desc="Re-fetches same boards with ETags — should304 most, minimal bandwidth."
    )

    # Phase 3: Warm steady-state (simulate queue distribution)
    print(f"\n{'='*75}")
    print("  Warm steady-state: boards spread across 4 pace queues")
    print(f"{'='*75}")
    # Simulate what HPS would assign: 10% fast, 20% medium, 30% slow, 40% floor
    conn = rdb.connect()
    now = int(time.time())
    boards = conn.execute("SELECT id FROM ats_boards WHERE is_active=1").fetchall()
    total = len(boards)
    fast_n = int(total * 0.10)
    med_n = int(total * 0.20)
    slow_n = int(total * 0.30)

    for i, (bid,) in enumerate(boards):
        if i < fast_n:
            q, hours = "fast", 3
        elif i < fast_n + med_n:
            q, hours = "medium", 6
        elif i < fast_n + med_n + slow_n:
            q, hours = "slow", 12
        else:
            q, hours = "floor", 24
        conn.execute(
            "UPDATE ats_boards SET poll_tier=?, next_poll_at=?, etag=? WHERE id=?",
            (q, now + hours * 3600, f'"warm-{i}"', bid))
    conn.commit()
    # Only make 5% due now (fast queue)
    conn.execute(
        "UPDATE ats_boards SET next_poll_at=0 WHERE poll_tier='fast'")
    conn.commit()

    due_now = conn.execute(
        "SELECT COUNT(*) FROM ats_boards WHERE is_active=1 AND next_poll_at<=0"
    ).fetchone()[0]

    r3 = run_phase(
        "Warm Steady-State",
        adapter_limit=due_now,
        desc=f"Only {due_now} fast-queue boards due (5k of 50k). Simulates normal 30-min run."
    )

    # Summary
    print(f"\n{'='*75}")
    print("  BENCHMARK COMPARISON SUMMARY")
    print(f"{'='*75}")
    print(f"  {'Metric':<30} {'Cold Start':<18} {'ETag Cache':<18} {'Warm Steady':<18}")
    print(f"  {'-'*84}")
    print(f"  {'Boards fetched':<30} {r1['fetched']:<18} {r2['fetched']:<18} {r3['fetched']:<18}")
    print(f"  {'Duration (s)':<30} {r1['duration']:<18.2f} {r2['duration']:<18.2f} {r3['duration']:<18.2f}")
    print(f"  {'Throughput (boards/s)':<30} {r1['fetched']/r1['duration']:<18.1f} {r2['fetched']/r2['duration']:<18.1f} {r3['fetched']/r3['duration']:<18.1f}")
    print(f"  {'Peak RSS (MB)':<30} {r1['peak_rss']:<18.2f} {r2['peak_rss']:<18.2f} {r3['peak_rss']:<18.2f}")
    print(f"  {'304 Not Modified':<30} {r1['not_modified']:<18} {r2['not_modified']:<18} {r3['not_modified']:<18}")
    print(f"  {'Jobs returned':<30} {r1['jobs']:<18} {r2['jobs']:<18} {r3['jobs']:<18}")
    print(f"\n[benchmark] All phases complete.")


if __name__ == "__main__":
    main()
