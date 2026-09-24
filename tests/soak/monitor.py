"""Sample both services in the delivery-enabled local soak into one CSV."""
import argparse
import csv
import json
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

SERVICES = {
    "feed": ("pigeon_feed_soak", "http://127.0.0.1:9109/metrics"),
    "bot": ("pigeon_bot_soak", "http://127.0.0.1:8000/metrics"),
}
WANTED = {
    "feed": (
        "feed_jobs_written_total", "feed_jobs_fetched_total", "feed_jobs_deduped_total",
        "feed_source_runs_total", "feed_target_polls_total", "feed_embedding_backlog",
        "feed_delivery_queue_depth", "feed_jobs_delivered_total",
        "feed_work_units_total", "feed_queue_units", "feed_queue_oldest_due_age_seconds",
        "process_resident_memory_bytes", "process_open_fds",
    ),
    "bot": (
        "bot_job_alerts_batches_total", "bot_job_alerts_jobs_total",
        "bot_alerts_enqueued_total", "bot_alerts_sent_total",
        "bot_matcher_provider_requests_total", "bot_matcher_provider_errors_total",
        "bot_outbox_depth", "bot_outbox_deepest_user", "bot_rate_limited_total",
        "bot_send_retries_total", "bot_send_abandoned_total",
        "process_resident_memory_bytes", "process_open_fds",
    ),
}
BOT_LABELLED = (
    "bot_alerts_sent_total_telegram_delivered",
    "bot_alerts_sent_total_telegram_failed",
    "bot_alerts_sent_total_telegram_suppressed",
    "bot_alerts_sent_total_synthetic_delivered",
    "bot_alerts_sent_total_synthetic_failed",
    "bot_alerts_sent_total_synthetic_suppressed",
)
SNAPSHOT_FIELDS = (
    "users_total", "users_ready", "users_real", "users_synthetic",
    "pending_total", "terminal_total", "oldest_ready_age_seconds",
    "pushed_telegram", "pushed_synthetic", "quota_closed", "quota_cooling",
    "quota_disabled_config", "shadow_done", "shadow_dead", "delivery_queued",
    "delivery_dead",
)


def sh(*args, timeout=25):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return result.stdout.strip() if result.returncode == 0 else ""
    except Exception:
        return ""


def _bytes(value):
    match = re.match(r"([\d.]+)\s*([KMGT]?i?B)", value.strip(), re.I)
    if not match:
        return 0
    number, unit = float(match.group(1)), match.group(2).upper().rstrip("B").rstrip("I")
    return int(number * {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}[unit])


def docker_stats(container):
    raw = sh("docker", "stats", "--no-stream", "--format", "{{json .}}", container)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        used, _, limit = (data.get("MemUsage") or "0B / 0B").partition("/")
        return {
            "mem_bytes": _bytes(used), "mem_limit": _bytes(limit),
            "cpu_pct": float((data.get("CPUPerc") or "0%").rstrip("%") or 0),
        }
    except Exception:
        return {}


def cgroup(container):
    files = ["memory.swap.current", "memory.events", "memory.pressure", "cpu.pressure"]
    script = "; echo @@; ".join(f"cat /sys/fs/cgroup/{name} 2>/dev/null" for name in files)
    raw = sh("docker", "exec", container, "sh", "-c", script)
    if not raw:
        return {}
    parts = raw.split("@@")
    out = {}
    if parts and parts[0].strip():
        out["swap_bytes"] = int(parts[0].strip().split()[0])
    if len(parts) > 1:
        match = re.search(r"oom_kill (\d+)", parts[1])
        out["oom_kills"] = int(match.group(1)) if match else 0
    for key, part in zip(("mem_pressure_total_us", "cpu_pressure_total_us"), parts[2:4]):
        match = re.search(r"some .*?total=(\d+)", part)
        out[key] = int(match.group(1)) if match else 0
    return out


def metrics(url, wanted):
    out = {}
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            body = response.read().decode("utf-8", "replace")
    except Exception:
        return out
    for line in body.splitlines():
        if line.startswith("#") or " " not in line:
            continue
        name, _, value = line.rpartition(" ")
        base = name.split("{")[0]
        if base in wanted:
            try:
                out[base] = out.get(base, 0.0) + float(value)
                if base == "bot_alerts_sent_total":
                    labels = dict(re.findall(r'(\w+)="([^"]*)"', name))
                    channel = labels.get("channel") or labels.get("surface")
                    status = labels.get("status")
                    if channel and status:
                        key = f"{base}_{channel}_{status}"
                        out[key] = out.get(key, 0.0) + float(value)
            except ValueError:
                pass
    return out


def matcher_snapshot(container="pigeon_bot_soak"):
    raw = sh("docker", "exec", container, "python", "-m", "tools.soak_snapshot", "--json",
             timeout=60)
    for line in reversed(raw.splitlines()):
        if not line.lstrip().startswith("{"):
            continue
        try:
            data = json.loads(line)
            return {
                "users_total": data.get("users_total", 0),
                "users_ready": data.get("users_ready", 0),
                "users_real": data.get("users_real", 0),
                "users_synthetic": data.get("users_synthetic", 0),
                "pending_total": data.get("pending_total", 0),
                "terminal_total": data.get("terminal_total", 0),
                "oldest_ready_age_seconds": data.get("oldest_ready_age_seconds", 0),
                "pushed_telegram": data.get("pushed", {}).get("telegram", 0),
                "pushed_synthetic": data.get("pushed", {}).get("synthetic", 0),
                "quota_closed": data.get("quota_states", {}).get("closed", 0),
                "quota_cooling": data.get("quota_states", {}).get("cooling", 0),
                "quota_disabled_config": data.get("quota_states", {}).get(
                    "disabled_config", 0),
                "shadow_done": data.get("shadow", {}).get("done", 0),
                "shadow_dead": data.get("shadow", {}).get("dead", 0),
                "delivery_queued": data.get("delivery", {}).get("queued", 0),
                "delivery_dead": data.get("delivery", {}).get("dead", 0),
            }
        except Exception:
            continue
    return {}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, default=6.0)
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--out", default="soak_samples.csv")
    parser.add_argument("--snapshot-every", type=int, default=10)
    args = parser.parse_args()

    resource = ("mem_bytes", "mem_limit", "mem_pct", "cpu_pct", "swap_bytes", "oom_kills",
                "mem_pressure_total_us", "cpu_pressure_total_us")
    columns = ["ts", "elapsed_min"]
    for service in SERVICES:
        columns += [f"{service}_{name}" for name in resource]
        columns += [f"{service}_{name}" for name in WANTED[service]]
    columns += [f"bot_{name}" for name in BOT_LABELLED]
    columns += [f"bot_snapshot_{name}" for name in SNAPSHOT_FIELDS]

    started = time.time()
    count = 0
    last_snapshot = {}
    with open(args.out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        print(f"sampling feed + bot every {args.interval:.0f}s for {args.hours}h -> {args.out}")
        while time.time() - started < args.hours * 3600:
            row = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "elapsed_min": round((time.time() - started) / 60, 1),
            }
            for service, (container, url) in SERVICES.items():
                values = docker_stats(container)
                values.update(cgroup(container))
                values.update(metrics(url, WANTED[service]))
                limit = values.get("mem_limit", 0)
                values["mem_pct"] = round(100 * values.get("mem_bytes", 0) / limit, 1) if limit else 0
                row.update({f"{service}_{key}": value for key, value in values.items()})
            if count % max(1, args.snapshot_every) == 0:
                last_snapshot = matcher_snapshot()
            row.update({f"bot_snapshot_{key}": value
                        for key, value in last_snapshot.items()})
            writer.writerow(row)
            handle.flush()
            count += 1
            if count % 10 == 1:
                print(
                    f"t+{row['elapsed_min']:5.1f}m "
                    f"feed={row.get('feed_mem_bytes', 0)/1e6:5.0f}MB/"
                    f"{row.get('feed_cpu_pct', 0):4.1f}% "
                    f"bot={row.get('bot_mem_bytes', 0)/1e6:5.0f}MB/"
                    f"{row.get('bot_cpu_pct', 0):4.1f}% "
                    f"outbox={row.get('bot_bot_outbox_depth', 0):.0f}", flush=True,
                )
            time.sleep(args.interval)
    print(f"done: {count} samples -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
