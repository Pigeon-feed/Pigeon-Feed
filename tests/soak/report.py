"""Validate and report one immutable integrated-soak evidence bundle."""
from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import Counter
from datetime import datetime
from pathlib import Path

SERVICES = ("feed", "bot")
REQUIRED_RESOURCE_FIELDS = (
    "mem_bytes", "mem_limit", "cpu_pct", "swap_bytes", "oom_kills",
    "mem_pressure_total_us", "cpu_pressure_total_us",
)


def number(row, key, default=0.0):
    try:
        value = row.get(key)
        return float(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def events(path):
    parsed = []
    if not path.exists():
        return parsed
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return parsed


def delta(samples, service, metric):
    key = f"{service}_{metric}"
    values = [number(row, key) for row in samples]
    return max(0.0, values[-1] - values[0]) if values else 0.0


def validate_bundle(run_dir):
    run_dir = Path(run_dir)
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("missing manifest")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != "pigeon-release-soak/v2":
        raise ValueError("unsupported manifest schema")
    if manifest.get("state") != "complete" or manifest.get("monitor_exit_code") != 0:
        raise ValueError("monitor did not complete successfully")
    if manifest.get("artifact_errors"):
        raise ValueError("monitor could not capture every required artifact")
    if not manifest.get("single_writer"):
        raise ValueError("single-writer evidence missing")
    if (run_dir / "monitor.lock").exists():
        raise ValueError("monitor ownership lock is still present")
    samples_path = run_dir / str((manifest.get("artifacts") or {}).get("samples") or "")
    if not samples_path.is_file():
        raise ValueError("missing samples artifact")
    with samples_path.open(encoding="utf-8", newline="") as handle:
        samples = list(csv.DictReader(handle))
    if not samples:
        raise ValueError("no samples")
    if int(manifest.get("sample_count") or -1) != len(samples):
        raise ValueError("manifest sample count does not match CSV")
    run_id = str(manifest.get("run_id") or "")
    if not run_id or any(row.get("run_id") != run_id for row in samples):
        raise ValueError("sample run IDs do not match manifest")
    return manifest, samples


def evaluate(run_dir):
    run_dir = Path(run_dir)
    manifest, samples = validate_bundle(run_dir)
    artifacts = manifest.get("artifacts") or {}
    logs = {service: events(run_dir / str(
        artifacts.get(f"{service}_log") or f"{service}.log"
    )) for service in SERVICES}
    checks = []

    def check(name, passed, detail):
        checks.append((name, bool(passed), detail))

    interval = float(manifest["sample_interval_seconds"])
    intended = float(manifest["intended_duration_seconds"])
    expected = max(1, int(intended // interval))
    coverage = len(samples) / expected
    check("scheduled sample coverage", coverage >= .98,
          f"actual={len(samples)} expected={expected} coverage={coverage:.2%}")
    timestamps = [datetime.fromisoformat(row["ts"]) for row in samples]
    unique_monotonic = len(set(timestamps)) == len(timestamps) and all(
        right > left for left, right in zip(timestamps, timestamps[1:]))
    check("sample timestamps are unique and monotonic", unique_monotonic,
          f"unique={len(set(timestamps))}/{len(timestamps)}")
    gaps = [(right - left).total_seconds() for left, right in zip(timestamps, timestamps[1:])]
    check("no unexplained sample gap", not gaps or max(gaps) <= interval * 2.05,
          f"max_gap={max(gaps) if gaps else 0:.1f}s limit={interval * 2.05:.1f}s")
    duration = number(samples[-1], "elapsed_min")
    minimum_minutes = max(0.0, (intended - interval * 1.05) / 60)
    check("full intended soak window completed", duration >= minimum_minutes,
          f"observed={duration:.1f}m required={minimum_minutes:.1f}m")

    for service in SERVICES:
        expected_id = str(manifest["containers"][service]["id"])
        ids = {row.get(f"{service}_container_id") for row in samples}
        check(f"{service}: stable expected container", ids == {expected_id}, str(ids))
        healthy_states = {"healthy", "none"} if service == "feed" else {"healthy"}
        unhealthy = [row for row in samples if row.get(f"{service}_container_health")
                     not in healthy_states]
        stopped = [row for row in samples if row.get(f"{service}_container_running") != "True"]
        check(f"{service}: continuously running and healthy", not unhealthy and not stopped,
              f"unhealthy={len(unhealthy)} stopped={len(stopped)}")
        valid = [row for row in samples if row.get(f"{service}_sample_ok") == "True" and all(
            row.get(f"{service}_{field}") not in (None, "")
            for field in REQUIRED_RESOURCE_FIELDS)]
        resource_coverage = len(valid) / len(samples)
        check(f"{service}: required resource coverage", resource_coverage >= .98,
              f"{len(valid)}/{len(samples)} ({resource_coverage:.2%})")
        mem = [number(row, f"{service}_mem_bytes", float("nan")) for row in valid]
        limits = [number(row, f"{service}_mem_limit", float("nan")) for row in valid]
        if mem and limits:
            quarter = max(1, len(mem) // 4)
            early = statistics.median(mem[quarter:2 * quarter] or mem[:quarter])
            late = statistics.median(mem[-quarter:])
            growth = 100 * (late - early) / early if early else float("inf")
            check(f"{service}: memory below limit", max(mem) < min(limits),
                  f"peak={max(mem)/1e6:.0f}MB limit={min(limits)/1e6:.0f}MB")
            check(f"{service}: memory stable", growth <= 10,
                  f"second-quarter={early/1e6:.0f}MB last-quarter={late/1e6:.0f}MB "
                  f"({growth:+.1f}%)")
            oom = max(number(row, f"{service}_oom_kills") for row in valid)
            check(f"{service}: no OOM kills", oom == 0, str(int(oom)))
        else:
            for label in ("memory below limit", "memory stable", "no OOM kills"):
                check(f"{service}: {label}", False, "no valid resource samples")

    bot_unhealthy = [row for row in samples if row.get("bot_health_http_status") != "200"
                     or row.get("bot_health_status") != "healthy"]
    bot_missing = [row for row in samples if row.get("bot_health_error")]
    check("bot HTTP health stayed healthy", not bot_unhealthy and not bot_missing,
          f"unhealthy={len(bot_unhealthy)} missing={len(bot_missing)}")
    catalog_ages = [number(row, "feed_feed_wellfound_catalog_age_seconds", -1)
                    for row in samples]
    check("Wellfound catalog stayed inside the 14-day release bound",
          bool(catalog_ages) and catalog_ages[-1] >= 0 and max(catalog_ages) <= 14 * 86400,
          f"latest={catalog_ages[-1] if catalog_ages else -1:.0f}s "
          f"peak={max(catalog_ages) if catalog_ages else -1:.0f}s")

    feed_counts = Counter(str(event.get("event") or "") for event in logs["feed"])
    bot_counts = Counter(str(event.get("event") or "") for event in logs["bot"])
    units = [event for event in logs["feed"] if event.get("event") == "dispatcher_unit_complete"]
    providers = Counter(str(event.get("provider") or event.get("source") or "unknown")
                        for event in units)
    failures = [event for event in logs["feed"] if event.get("event") in {
        "dispatcher_unit_failed", "dispatcher_pipeline_failed", "job_misfired"}]
    check("dispatcher completed work", bool(units), f"{len(units)} units; {dict(providers)}")
    check("dispatcher had no internal failures", not failures, f"{len(failures)}")
    provider_text = " ".join(providers).casefold()
    for family in ("ats", "workday", "jobspy", "niche", "wellfound"):
        check(f"dispatcher exercised {family}", family in provider_text, str(dict(providers)))

    received = delta(samples, "bot", "bot_job_alerts_jobs_total")
    enqueued = delta(samples, "bot", "bot_alerts_enqueued_total")
    sent = delta(samples, "bot", "bot_alerts_sent_total")
    telegram_delivered = delta(samples, "bot", "bot_alerts_sent_total_telegram_delivered")
    telegram_failed = delta(samples, "bot", "bot_alerts_sent_total_telegram_failed")
    synthetic_delivered = delta(samples, "bot", "bot_alerts_sent_total_synthetic_delivered")
    provider_requests = delta(samples, "bot", "bot_matcher_provider_requests_total")
    provider_errors = delta(samples, "bot", "bot_matcher_provider_errors_total")
    abandoned = delta(samples, "bot", "bot_send_abandoned_total")
    outboxes = [number(row, "bot_bot_outbox_depth") for row in samples]
    check("feed reached bot intake", received > 0, f"{int(received)} jobs")
    check("hosted matcher executed", provider_requests > 0,
          f"{int(provider_requests)} requests, {int(provider_errors)} errors")
    check("matcher enqueued at least one alert", enqueued > 0, f"{int(enqueued)}")
    check("dev Telegram send succeeded", telegram_delivered > 0,
          f"delivered={int(telegram_delivered)} failed={int(telegram_failed)}")
    check("synthetic delivery lifecycle executed", synthetic_delivered > 0,
          f"{int(synthetic_delivered)} synthetic successes")
    check("no messages abandoned", abandoned == 0, str(int(abandoned)))
    check("outbox drained", outboxes[-1] <= max(1, outboxes[0]),
          f"start={outboxes[0]:.0f} peak={max(outboxes):.0f} end={outboxes[-1]:.0f}")

    ready = [number(row, "bot_snapshot_users_ready") for row in samples]
    real = [number(row, "bot_snapshot_users_real") for row in samples]
    synthetic = [number(row, "bot_snapshot_users_synthetic") for row in samples]
    pending = [number(row, "bot_snapshot_pending_total") for row in samples]
    terminal = [number(row, "bot_snapshot_terminal_total") for row in samples]
    oldest = [number(row, "bot_snapshot_oldest_ready_age_seconds") for row in samples]
    check("soak population is matching-ready",
          ready[-1] >= 3 and real[-1] >= 1 and synthetic[-1] >= 1,
          f"ready={ready[-1]:.0f} real={real[-1]:.0f} synthetic={synthetic[-1]:.0f}")
    check("matcher completed durable work", terminal[-1] > terminal[0],
          f"start={terminal[0]:.0f} end={terminal[-1]:.0f}")
    final_pending_limit = max(100.0, (terminal[-1] - terminal[0]) * .10)
    check("matcher backlog converged", pending[-1] <= final_pending_limit,
          f"start={pending[0]:.0f} peak={max(pending):.0f} end={pending[-1]:.0f} "
          f"limit={final_pending_limit:.0f}")
    check("matcher ready work stayed inside one hour", max(oldest) <= 3600,
          f"peak_oldest={max(oldest):.0f}s")
    dead = number(samples[-1], "bot_snapshot_shadow_dead") + number(
        samples[-1], "bot_snapshot_delivery_dead")
    check("no terminal matcher or delivery failures", dead == 0, str(int(dead)))

    counters = {
        "received": received, "enqueued": enqueued, "sent": sent,
        "telegram_delivered": telegram_delivered, "synthetic_delivered": synthetic_delivered,
        "provider_requests": provider_requests, "provider_errors": provider_errors,
        "retries": delta(samples, "bot", "bot_send_retries_total"),
        "rate_limited": delta(samples, "bot", "bot_rate_limited_total"),
        "abandoned": abandoned,
        "stale": feed_counts.get("delivery_stale_dropped", 0) + bot_counts.get(
            "outbox_stale_dropped", 0),
    }
    return {"manifest": manifest, "samples": samples, "checks": checks,
            "counters": counters, "events": {"feed": feed_counts, "bot": bot_counts}}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args(argv)
    try:
        result = evaluate(Path(args.run_dir))
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"INVALID SOAK EVIDENCE: {exc}")
        return 2
    checks = result["checks"]
    failed = sum(not passed for _, passed, _ in checks)
    duration = number(result["samples"][-1], "elapsed_min")
    print(f"SOAK REPORT - {duration:.1f} minutes, {len(result['samples'])} samples")
    for name, passed, detail in checks:
        print(f"{'PASS' if passed else 'FAIL'}  {name}: {detail}")
    counters = result["counters"]
    print("\nObserved pipeline counters")
    print("  intake={received:.0f} enqueued={enqueued:.0f} sends={sent:.0f} "
          "telegram_delivered={telegram_delivered:.0f} "
          "synthetic_delivered={synthetic_delivered:.0f} "
          "provider_requests={provider_requests:.0f} provider_errors={provider_errors:.0f}"
          .format(**counters))
    print("  Telegram retries={retries:.0f} rate_limits={rate_limited:.0f} "
          "abandoned={abandoned:.0f} stale_drops={stale}".format(**counters))
    print(f"  feed events={dict(result['events']['feed'].most_common(15))}")
    print(f"  bot events={dict(result['events']['bot'].most_common(15))}")
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
