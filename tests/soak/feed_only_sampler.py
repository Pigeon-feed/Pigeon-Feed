"""Feed-only soak sampler: the feed columns of tests/soak/monitor.py, without the bot.

    python tests/soak/feed_only_sampler.py --hours 2 --interval 30 --out temp_files/feed-soak-<id>

Writes samples.csv (one row per interval), metrics_final.prom and a manifest. The column names
match the monitor's feed_* columns, so a run can be compared with an earlier full soak.
"""
import argparse
import csv
import json
import os
import subprocess
import time
import urllib.request
from datetime import datetime, timezone

CONTAINER = "pigeon_feed_soak2"
METRICS_URL = "http://127.0.0.1:9110/metrics"
SUMMED = ("feed_jobs_written_total", "feed_jobs_fetched_total", "feed_jobs_deduped_total",
          "feed_source_runs_total", "feed_target_polls_total", "feed_jobs_delivered_total",
          "feed_work_units_total", "feed_queue_units", "feed_dispatch_claims_total",
          "feed_dispatch_fetch_exceptions_total", "feed_phone_starts_total")
MAXED = ("feed_queue_oldest_due_age_seconds",)
SCALAR = ("process_resident_memory_bytes", "feed_dispatch_handoff_wait_seconds_total")


def metrics_text():
    with urllib.request.urlopen(METRICS_URL, timeout=10) as response:
        return response.read().decode("utf-8", errors="replace")


def parse(text):
    """{metric: [(labels_text, value)]} for the families we sample."""
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name_labels, _, value = line.rpartition(" ")
        name = name_labels.split("{", 1)[0]
        labels = name_labels[len(name):]
        try:
            out.setdefault(name, []).append((labels, float(value)))
        except ValueError:
            continue
    return out


def docker_stats():
    result = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemUsage}}", CONTAINER],
        capture_output=True, text=True, timeout=30)
    if result.returncode != 0 or "|" not in result.stdout:
        return None, None
    cpu, mem = result.stdout.strip().split("|", 1)
    return float(cpu.rstrip("%")), mem.split("/")[0].strip()


def lane_values(parsed, name, label):
    values = {}
    for labels, value in parsed.get(name, []):
        for part in labels.strip("{}").split(","):
            key, _, raw = part.partition("=")
            if key == label:
                lane = raw.strip('"')
                values[lane] = values.get(lane, 0.0) + value
    return values


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=2.0)
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=False)
    started = time.time()
    manifest = {"started_at": datetime.now(timezone.utc).isoformat(), "container": CONTAINER,
                "hours": args.hours, "interval": args.interval,
                "commit": subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                                         text=True).stdout.strip()}
    json.dump(manifest, open(os.path.join(args.out, "manifest.json"), "w"), indent=2)
    with open(os.path.join(args.out, "samples.csv"), "w", newline="") as handle:
        writer = None
        while time.time() - started < args.hours * 3600:
            row = {"ts": datetime.now(timezone.utc).isoformat(),
                   "elapsed_min": round((time.time() - started) / 60, 2)}
            try:
                parsed = parse(metrics_text())
                row["ok"] = 1
                for name in SUMMED:
                    row[name] = sum(value for _l, value in parsed.get(name, []))
                for name in MAXED:
                    row[name] = max((value for _l, value in parsed.get(name, [])), default=0)
                for name in SCALAR:
                    row[name] = sum(value for _l, value in parsed.get(name, []))
                units = lane_values(parsed, "feed_work_units_total", "lane")
                row["units_by_lane"] = json.dumps(units, sort_keys=True)
                row["picks_floor"] = json.dumps(lane_values(
                    {"x": [(l, v) for l, v in parsed.get("feed_dispatch_picks_total", [])
                           if 'reason="floor"' in l]}, "x", "lane"), sort_keys=True)
            except Exception as exc:
                row["ok"] = 0
                row["error"] = str(exc)[:200]
            row["cpu_pct"], row["mem"] = docker_stats()
            if writer is None:
                fields = list(row.keys()) + [k for k in ("error",) if k not in row]
                writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
                writer.writeheader()
            writer.writerow(row)
            handle.flush()
            print(f"t+{row['elapsed_min']:6.1f}m ok={row.get('ok')} cpu={row['cpu_pct']} "
                  f"mem={row['mem']} units={row.get('feed_work_units_total')}", flush=True)
            time.sleep(args.interval)
    try:
        open(os.path.join(args.out, "metrics_final.prom"), "w").write(metrics_text())
    except Exception:
        pass
    manifest["finished_at"] = datetime.now(timezone.utc).isoformat()
    json.dump(manifest, open(os.path.join(args.out, "manifest.json"), "w"), indent=2)


if __name__ == "__main__":
    raise SystemExit(main())
