"""Create one immutable, fail-closed evidence bundle for the integrated release soak."""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SERVICES = {
    "feed": ("pigeon_feed_soak", "http://127.0.0.1:9109/metrics"),
    "bot": ("pigeon_bot_soak", "http://127.0.0.1:8000/metrics"),
}
BOT_HEALTH_URL = "http://127.0.0.1:8000/health"
WANTED = {
    "feed": (
        "feed_jobs_written_total", "feed_jobs_fetched_total", "feed_jobs_deduped_total",
        "feed_source_runs_total", "feed_target_polls_total", "feed_embedding_backlog",
        "feed_delivery_queue_depth", "feed_jobs_delivered_total", "feed_work_units_total",
        "feed_queue_units", "feed_queue_oldest_due_age_seconds",
        "feed_wellfound_catalog_age_seconds",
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
    "bot_alerts_sent_total_telegram_delivered", "bot_alerts_sent_total_telegram_failed",
    "bot_alerts_sent_total_telegram_suppressed",
    "bot_alerts_sent_total_synthetic_delivered", "bot_alerts_sent_total_synthetic_failed",
    "bot_alerts_sent_total_synthetic_suppressed",
)
SNAPSHOT_FIELDS = (
    "users_total", "users_ready", "users_real", "users_synthetic", "pending_total",
    "terminal_total", "oldest_ready_age_seconds", "pushed_telegram", "pushed_synthetic",
    "quota_closed", "quota_cooling", "quota_disabled_config", "shadow_done", "shadow_dead",
    "delivery_queued", "delivery_dead",
)
RESOURCE_FIELDS = (
    "mem_bytes", "mem_limit", "mem_pct", "cpu_pct", "swap_bytes", "oom_kills",
    "mem_pressure_total_us", "cpu_pressure_total_us",
)


@dataclass(frozen=True)
class CommandResult:
    stdout: str = ""
    stderr: str = ""
    returncode: int | None = None
    timed_out: bool = False

    @property
    def ok(self):
        return not self.timed_out and self.returncode == 0

    @property
    def reason(self):
        if self.timed_out:
            return "timeout"
        if self.returncode is None:
            return "start_failed"
        if self.returncode:
            detail = re.sub(r"\s+", " ", self.stderr.strip())[:240]
            return f"exit_{self.returncode}" + (f":{detail}" if detail else "")
        return ""


class EvidenceFailure(RuntimeError):
    pass


def failure_limit_reached(streaks, key, failed, *, limit=3):
    """Track consecutive missing samples; successful evidence resets only its own streak."""
    streaks[key] = streaks.get(key, 0) + 1 if failed else 0
    return streaks[key] >= limit


def sh(*args, timeout=25):
    """Run a bounded child and preserve its failure reason."""
    proc = None
    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        stdout, stderr = proc.communicate(timeout=timeout)
        return CommandResult(stdout.strip(), stderr.strip(), proc.returncode, False)
    except subprocess.TimeoutExpired:
        if proc is not None:
            proc.kill()
            stdout, stderr = proc.communicate()
            return CommandResult(stdout.strip(), stderr.strip(), proc.returncode, True)
        return CommandResult(timed_out=True)
    except KeyboardInterrupt:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        raise
    except Exception as exc:
        return CommandResult(stderr=f"{type(exc).__name__}:{exc}"[:240])


def _bytes(value):
    match = re.fullmatch(r"\s*([\d.]+)\s*([KMGT]?i?B)\s*", str(value), re.I)
    if not match:
        return None
    number, unit = float(match.group(1)), match.group(2).upper().rstrip("B").rstrip("I")
    return int(number * {"": 1, "K": 1024, "M": 1024**2,
                         "G": 1024**3, "T": 1024**4}[unit])


def docker_inspect(container):
    result = sh("docker", "inspect", container)
    if not result.ok:
        return {}, f"inspect:{result.reason}"
    try:
        item = json.loads(result.stdout)[0]
        state = item.get("State") or {}
        return {
            "container_id": str(item.get("Id") or ""),
            "container_running": bool(state.get("Running")),
            "container_status": str(state.get("Status") or "unknown"),
            "container_health": str((state.get("Health") or {}).get("Status") or "none"),
            "container_image_id": str(item.get("Image") or ""),
        }, ""
    except (IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return {}, f"inspect_json:{type(exc).__name__}"


def docker_stats(container):
    result = sh("docker", "stats", "--no-stream", "--format", "{{json .}}", container)
    if not result.ok:
        return {}, f"stats:{result.reason}"
    try:
        data = json.loads(result.stdout)
        used, separator, limit = (data.get("MemUsage") or "").partition("/")
        used_bytes, limit_bytes = _bytes(used), _bytes(limit)
        if not separator or used_bytes is None or limit_bytes in (None, 0):
            raise ValueError("invalid memory usage")
        return {
            "mem_bytes": used_bytes, "mem_limit": limit_bytes,
            "cpu_pct": float((data.get("CPUPerc") or "").rstrip("%")),
        }, ""
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return {}, f"stats_parse:{type(exc).__name__}"


def cgroup(container):
    files = ["memory.swap.current", "memory.events", "memory.pressure", "cpu.pressure"]
    script = "; echo @@; ".join(f"cat /sys/fs/cgroup/{name}" for name in files)
    result = sh("docker", "exec", container, "sh", "-c", script)
    if not result.ok:
        return {}, f"cgroup:{result.reason}"
    try:
        parts = result.stdout.split("@@")
        if len(parts) != 4:
            raise ValueError("wrong part count")
        out = {"swap_bytes": int(parts[0].strip().split()[0])}
        match = re.search(r"oom_kill (\d+)", parts[1])
        if not match:
            raise ValueError("missing oom_kill")
        out["oom_kills"] = int(match.group(1))
        for key, part in zip(("mem_pressure_total_us", "cpu_pressure_total_us"), parts[2:4]):
            match = re.search(r"some .*?total=(\d+)", part)
            if not match:
                raise ValueError(f"missing {key}")
            out[key] = int(match.group(1))
        return out, ""
    except (IndexError, TypeError, ValueError) as exc:
        return {}, f"cgroup_parse:{type(exc).__name__}"


def http_get(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return int(response.status), response.read().decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace"), ""
    except Exception as exc:
        return None, "", f"http:{type(exc).__name__}"


def metrics(url, wanted):
    status, body, error = http_get(url)
    if error or status != 200:
        return {}, error or f"http_status:{status}", status
    out = {}
    for line in body.splitlines():
        if line.startswith("#") or " " not in line:
            continue
        name, _, value = line.rpartition(" ")
        base = name.split("{")[0]
        if base not in wanted:
            continue
        try:
            if base.endswith("_age_seconds"):
                # An age gauge is per lane; the worst lane is the answer.  A sum of 14 lane
                # ages is not an age of anything (16,120 s was reported that way).
                out[base] = max(out.get(base, float("-inf")), float(value))
            else:
                out[base] = out.get(base, 0.0) + float(value)
            if base == "bot_alerts_sent_total":
                labels = dict(re.findall(r'(\w+)="([^"]*)"', name))
                channel = labels.get("channel") or labels.get("surface")
                status_label = labels.get("status")
                if channel and status_label:
                    key = f"{base}_{channel}_{status_label}"
                    out[key] = out.get(key, 0.0) + float(value)
        except ValueError:
            continue
    return out, "", status


def bot_health():
    status, body, error = http_get(BOT_HEALTH_URL)
    if error:
        return {}, error
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return {"bot_health_http_status": status}, "health_json:invalid"
    return {
        "bot_health_http_status": status,
        "bot_health_status": str(data.get("status") or "unknown")[:32],
        "bot_health_critical_tasks": json.dumps(
            data.get("critical_tasks") or {}, sort_keys=True, separators=(",", ":")
        )[:2000],
        "bot_health_delivery_reset": str(data.get("delivery_reset") or "unknown")[:64],
    }, ""


def matcher_snapshot(container="pigeon_bot_soak"):
    result = sh("docker", "exec", container, "python", "-m", "tools.soak_snapshot", "--json",
                timeout=60)
    if not result.ok:
        return {}, f"snapshot:{result.reason}"
    for line in reversed(result.stdout.splitlines()):
        if not line.lstrip().startswith("{"):
            continue
        try:
            data = json.loads(line)
            return {
                "users_total": data.get("users_total"), "users_ready": data.get("users_ready"),
                "users_real": data.get("users_real"),
                "users_synthetic": data.get("users_synthetic"),
                "pending_total": data.get("pending_total"),
                "terminal_total": data.get("terminal_total"),
                "oldest_ready_age_seconds": data.get("oldest_ready_age_seconds"),
                "pushed_telegram": (data.get("pushed") or {}).get("telegram", 0),
                "pushed_synthetic": (data.get("pushed") or {}).get("synthetic", 0),
                "quota_closed": (data.get("quota_states") or {}).get("closed", 0),
                "quota_cooling": (data.get("quota_states") or {}).get("cooling", 0),
                "quota_disabled_config": (data.get("quota_states") or {}).get(
                    "disabled_config", 0),
                "shadow_done": (data.get("shadow") or {}).get("done", 0),
                "shadow_dead": (data.get("shadow") or {}).get("dead", 0),
                "delivery_queued": (data.get("delivery") or {}).get("queued", 0),
                "delivery_dead": (data.get("delivery") or {}).get("dead", 0),
            }, ""
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return {}, "snapshot_json:missing"


def _write_manifest(path, manifest, *, initial=False):
    if initial:
        with path.open("x", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, sort_keys=True)
            handle.write("\n")
        return
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with temp.open("x", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp, path)


def _git_commit(path):
    result = sh("git", "-C", str(path), "rev-parse", "HEAD")
    return result.stdout if result.ok else None


def create_run(run_root, *, run_id, hours, interval, argv):
    run_id = run_id or f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:10]}"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{8,96}", run_id):
        raise EvidenceFailure("invalid run id")
    run_dir = Path(run_root) / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    lock = run_dir / "monitor.lock"
    lock_handle = lock.open("x", encoding="utf-8")
    lock_handle.write(f"pid={os.getpid()}\n")
    lock_handle.flush()
    manifest = {
        "schema": "pigeon-release-soak/v2", "run_id": run_id, "state": "starting",
        "monitor_pid": os.getpid(), "started_at": datetime.now(timezone.utc).isoformat(),
        "intended_duration_seconds": float(hours) * 3600,
        "sample_interval_seconds": float(interval), "command": list(argv),
        "artifacts": {"samples": "samples.csv", "feed_log": "feed.log",
                      "bot_log": "bot.log"},
        "single_writer": True,
    }
    manifest_path = run_dir / "manifest.json"
    _write_manifest(manifest_path, manifest, initial=True)
    inspected = {}
    try:
        for service, (container, _) in SERVICES.items():
            data, error = docker_inspect(container)
            if error or not data.get("container_running"):
                raise EvidenceFailure(f"{service} preflight failed: {error or data}")
            inspected[service] = data
    except Exception as exc:
        manifest.update({"state": "invalid", "monitor_exit_code": 1,
                         "finished_at": datetime.now(timezone.utc).isoformat(),
                         "failure": f"{type(exc).__name__}:{exc}"[:500]})
        _write_manifest(manifest_path, manifest)
        lock_handle.close()
        lock.unlink(missing_ok=True)
        raise
    repo = Path(__file__).resolve().parents[2]
    manifest.update({
        "state": "running",
        "commits": {"feed": _git_commit(repo), "bot": _git_commit(repo.parent / "bot")},
        "containers": {service: {
            "name": SERVICES[service][0], "id": data["container_id"],
            "image_id": data["container_image_id"],
        } for service, data in inspected.items()},
    })
    _write_manifest(manifest_path, manifest)
    return run_dir, lock, lock_handle, manifest


def _capture_logs(run_dir, manifest):
    for service, (container, _) in SERVICES.items():
        result = sh("docker", "logs", "--since", manifest["started_at"], container, timeout=180)
        with (run_dir / f"{service}.log").open("x", encoding="utf-8") as handle:
            handle.write(result.stdout)
            if result.stderr:
                handle.write("\n" + result.stderr)
        if not result.ok:
            manifest.setdefault("artifact_errors", {})[f"{service}_log"] = result.reason


def _columns():
    columns = ["run_id", "ts", "elapsed_min"]
    for service in SERVICES:
        columns += [f"{service}_{name}" for name in (
            "container_id", "container_running", "container_status", "container_health",
            "sample_ok", "sample_error", "metrics_http_status", *RESOURCE_FIELDS,
        )]
        columns += [f"{service}_{name}" for name in WANTED[service]]
    columns += [f"bot_{name}" for name in BOT_LABELLED]
    columns += ["bot_health_http_status", "bot_health_status",
                "bot_health_critical_tasks", "bot_health_delivery_reset",
                "bot_health_error", "bot_snapshot_error"]
    columns += [f"bot_snapshot_{name}" for name in SNAPSHOT_FIELDS]
    return columns


def run_monitor(args, argv=None):
    run_dir = lock = lock_handle = manifest = None
    exit_code, interruption = 1, None
    try:
        run_dir, lock, lock_handle, manifest = create_run(
            args.run_root, run_id=args.run_id, hours=args.hours, interval=args.interval,
            argv=argv or sys.argv,
        )
        started, count, last_snapshot = time.monotonic(), 0, {}
        consecutive_failures = {service: 0 for service in SERVICES}
        health_failures = 0
        with (run_dir / "samples.csv").open("x", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=_columns(), extrasaction="ignore")
            writer.writeheader()
            print(f"run {manifest['run_id']}: every {args.interval:.0f}s for "
                  f"{args.hours}h -> {run_dir}", flush=True)
            while time.monotonic() - started < args.hours * 3600:
                row = {"run_id": manifest["run_id"],
                       "ts": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                       "elapsed_min": round((time.monotonic() - started) / 60, 3)}
                fatal = None
                for service, (container, url) in SERVICES.items():
                    values, errors = {}, []
                    for getter in (docker_inspect, docker_stats, cgroup):
                        received, error = getter(container)
                        values.update(received)
                        if error:
                            errors.append(error)
                    if values.get("container_id") != manifest["containers"][service]["id"]:
                        errors.append("container_id_changed")
                    if values.get("container_running") is False:
                        fatal = f"{service} container exited"
                    metric_values, error, status = metrics(url, WANTED[service])
                    values["metrics_http_status"] = status
                    values.update(metric_values)
                    if error:
                        errors.append(f"metrics:{error}")
                    if values.get("mem_limit"):
                        values["mem_pct"] = round(
                            100 * values["mem_bytes"] / values["mem_limit"], 1)
                    values["sample_ok"] = not errors
                    values["sample_error"] = "|".join(errors)[:1000]
                    if failure_limit_reached(consecutive_failures, service, bool(errors)):
                        fatal = f"{service} missing required evidence for three samples"
                    row.update({f"{service}_{key}": value for key, value in values.items()})
                health, health_error = bot_health()
                row.update(health)
                row["bot_health_error"] = health_error
                health_state = {"health": health_failures}
                if failure_limit_reached(health_state, "health", bool(health_error)):
                    fatal = "bot health missing for three samples"
                health_failures = health_state["health"]
                if count % max(1, args.snapshot_every) == 0:
                    snapshot, snapshot_error = matcher_snapshot()
                    if snapshot:
                        last_snapshot = snapshot
                    row["bot_snapshot_error"] = snapshot_error
                row.update({f"bot_snapshot_{key}": value for key, value in last_snapshot.items()})
                writer.writerow(row)
                handle.flush()
                count += 1
                if count % 10 == 1:
                    print(f"t+{row['elapsed_min']:6.1f}m "
                          f"feed={float(row.get('feed_mem_bytes') or 0)/1e6:5.0f}MB/"
                          f"{float(row.get('feed_cpu_pct') or 0):4.1f}% "
                          f"bot={float(row.get('bot_mem_bytes') or 0)/1e6:5.0f}MB/"
                          f"{float(row.get('bot_cpu_pct') or 0):4.1f}% "
                          f"health={row.get('bot_health_status') or 'missing'}", flush=True)
                if fatal:
                    raise EvidenceFailure(fatal)
                remaining = args.hours * 3600 - (time.monotonic() - started)
                if remaining > 0:
                    time.sleep(min(args.interval, remaining))
        manifest["sample_count"], manifest["state"], exit_code = count, "complete", 0
    except KeyboardInterrupt:
        interruption, exit_code = "interrupted", 130
    except Exception as exc:
        interruption = f"{type(exc).__name__}:{exc}"[:500]
        print(interruption, file=sys.stderr, flush=True)
    finally:
        if manifest is not None and run_dir is not None:
            manifest["finished_at"] = datetime.now(timezone.utc).isoformat()
            manifest["monitor_exit_code"] = exit_code
            if interruption:
                manifest["state"] = "invalid/interrupted" if exit_code == 130 else "invalid"
                manifest["failure"] = interruption
            try:
                _capture_logs(run_dir, manifest)
            except Exception as exc:
                manifest.setdefault("artifact_errors", {})["logs"] = type(exc).__name__
            _write_manifest(run_dir / "manifest.json", manifest)
        if lock_handle is not None:
            lock_handle.close()
        if lock is not None:
            lock.unlink(missing_ok=True)
    return exit_code


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, default=6.0)
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--run-root", default="temp_files/soak-runs")
    parser.add_argument("--run-id")
    parser.add_argument("--snapshot-every", type=int, default=10)
    args = parser.parse_args(argv)
    if args.hours <= 0 or args.interval <= 0 or args.snapshot_every <= 0:
        parser.error("hours, interval and snapshot-every must be positive")
    return run_monitor(args, argv=[sys.argv[0], *(argv or sys.argv[1:])])


if __name__ == "__main__":
    sys.exit(main())
