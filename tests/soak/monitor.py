"""Sample the soak container every 30s into a CSV.

The point is to answer ONE question the unit tests cannot: does this hold up for hours on a
1 OCPU / 1 GB / 2 GB-swap box, or does it slowly degrade?

Swap is why the sampling is shaped this way. With 2 GB of swap the container will not usually be
OOM-killed -- it will thrash, and thrashing on a single core looks like everything getting slower
rather than anything breaking. So the load-bearing columns are `memory.pressure` (how long tasks
actually stalled waiting on memory) and `swap_bytes`, not a kill counter.

    python tests/soak/monitor.py            # runs until interrupted
    python tests/soak/monitor.py --hours 5
"""
import argparse
import csv
import json
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

CONTAINER = "pigeon_feed_soak"
METRICS = "http://127.0.0.1:9109/metrics"
OUT = "soak_samples.csv"

# Counters worth a column, using the names the app actually exports (checked against
# /metrics -- an invented name silently writes an empty column, which is worse than no column).
#
# `process_resident_memory_bytes` is the PYTHON process's own RSS, which is not the same number
# as the cgroup's `memory.current`: the cgroup also counts page cache and any child process. Both
# are recorded because the gap between them is what says whether growth is the app or the cache.
WANTED = ("feed_jobs_written_total", "feed_jobs_fetched_total", "feed_jobs_deduped_total",
          "feed_source_runs_total", "feed_target_polls_total", "feed_embedding_backlog",
          "feed_delivery_queue_depth", "feed_listing_rows_new_total",
          "process_resident_memory_bytes", "process_open_fds",
          "python_gc_objects_collected_total")


def sh(*args, timeout=25):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def docker_stats():
    """-> (mem_bytes, mem_limit_bytes, cpu_pct). Empty container -> zeros."""
    raw = sh("docker", "stats", "--no-stream", "--format", "{{json .}}", CONTAINER)
    if not raw:
        return 0, 0, 0.0
    try:
        d = json.loads(raw)
    except Exception:
        return 0, 0, 0.0

    def to_bytes(tok):
        m = re.match(r"([\d.]+)\s*([KMGT]?i?B)", tok.strip(), re.I)
        if not m:
            return 0
        n, unit = float(m.group(1)), m.group(2).upper().rstrip("B").rstrip("I")
        return int(n * {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}[unit])

    used, _, lim = (d.get("MemUsage") or "0B / 0B").partition("/")
    cpu = float((d.get("CPUPerc") or "0%").rstrip("%") or 0)
    return to_bytes(used), to_bytes(lim), cpu


_CG_FILES = ["/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.swap.current",
             "/sys/fs/cgroup/memory.events", "/sys/fs/cgroup/memory.pressure",
             "/sys/fs/cgroup/cpu.pressure"]
_CG_KEYS = ["mem_current", "swap_bytes", "mem_events", "mem_pressure", "cpu_pressure"]
_SENTINEL = "@@"


def cgroup():
    """Read the container's own cgroup counters. This is where swap and stall time live.

    ONE `docker exec` per sample, not one per file. Each exec spawns a process INSIDE the
    container and therefore competes for the single core we are trying to measure; five of them
    every 30 seconds would be the monitor measuring itself.
    """
    script = f"; echo {_SENTINEL}; ".join(f"cat {f} 2>/dev/null" for f in _CG_FILES)
    blob = sh("docker", "exec", CONTAINER, "sh", "-c", script)
    if not blob:
        return {}
    parts = blob.split(_SENTINEL)
    out = {}
    for key, raw in zip(_CG_KEYS, parts):
        raw = raw.strip()
        if not raw:
            continue
        if key in ("mem_current", "swap_bytes"):
            out[key] = int(raw.split()[0]) if raw.split() else 0
        elif key == "mem_events":
            # `oom_kill N` -- the count that says the limit was actually fatal.
            m = re.search(r"oom_kill (\d+)", raw)
            out["oom_kills"] = int(m.group(1)) if m else 0
            m = re.search(r"\bhigh (\d+)", raw)
            out["mem_high_events"] = int(m.group(1)) if m else 0
        else:
            # "some avg10=0.00 ... total=12345" -- total is cumulative microseconds stalled,
            # which is the honest measure. avg10 only shows a spike if you happen to look.
            m = re.search(r"some .*?total=(\d+)", raw)
            out[key + "_total_us"] = int(m.group(1)) if m else 0
    return out


def metrics():
    out = {}
    try:
        with urllib.request.urlopen(METRICS, timeout=5) as r:
            body = r.read().decode("utf-8", "replace")
    except Exception:
        return out
    for line in body.splitlines():
        if line.startswith("#") or " " not in line:
            continue
        name, _, val = line.rpartition(" ")
        base = name.split("{")[0]
        if base in WANTED:
            try:
                out[base] = out.get(base, 0.0) + float(val)
            except ValueError:
                pass
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=5.0)
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--out", default=OUT)
    a = ap.parse_args()

    cols = ["ts", "elapsed_min", "mem_bytes", "mem_limit", "mem_pct", "cpu_pct",
            "swap_bytes", "oom_kills", "mem_high_events",
            "mem_pressure_total_us", "cpu_pressure_total_us"] + list(WANTED)
    f = open(a.out, "w", newline="", encoding="utf-8")
    w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
    w.writeheader()

    t0 = time.time()
    print(f"sampling {CONTAINER} every {a.interval:.0f}s for {a.hours}h -> {a.out}")
    n = 0
    while time.time() - t0 < a.hours * 3600:
        mem, lim, cpu = docker_stats()
        row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "elapsed_min": round((time.time() - t0) / 60, 1),
               "mem_bytes": mem, "mem_limit": lim,
               "mem_pct": round(100 * mem / lim, 1) if lim else 0,
               "cpu_pct": cpu}
        row.update(cgroup())
        row.update(metrics())
        w.writerow(row)
        f.flush()
        n += 1
        if n % 10 == 1:
            print(f"  t+{row['elapsed_min']:6.1f}m  mem {mem/1e6:6.1f}MB ({row['mem_pct']}%)  "
                  f"swap {row.get('swap_bytes', 0)/1e6:6.1f}MB  cpu {cpu:5.1f}%  "
                  f"oom {row.get('oom_kills', 0)}", flush=True)
        time.sleep(a.interval)
    f.close()
    print(f"done: {n} samples -> {a.out}")


if __name__ == "__main__":
    sys.exit(main())
