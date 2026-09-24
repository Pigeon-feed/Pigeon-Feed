"""Produce a two-service soak verdict from samples plus feed/bot container logs."""
import argparse
import csv
import json
import statistics
import subprocess
from collections import Counter

CONTAINERS = {"feed": "pigeon_feed_soak", "bot": "pigeon_bot_soak"}


def number(row, key):
    try:
        return float(row.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def events(container, since):
    result = subprocess.run(
        ["docker", "logs", "--since", since, container], capture_output=True,
        text=True, timeout=180,
    )
    parsed = []
    for line in (result.stdout + result.stderr).splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed.append(json.loads(line))
        except Exception:
            pass
    return parsed


def delta(samples, service, metric):
    key = f"{service}_{metric}"
    values = [number(row, key) for row in samples]
    return max(0.0, values[-1] - values[0]) if values else 0.0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", required=True)
    parser.add_argument("--since", default="7h")
    args = parser.parse_args()
    with open(args.samples, encoding="utf-8") as handle:
        samples = list(csv.DictReader(handle))
    if not samples:
        raise SystemExit("no samples")

    logs = {name: events(container, args.since) for name, container in CONTAINERS.items()}
    checks = []

    def check(name, passed, detail):
        checks.append((name, bool(passed), detail))

    for service in CONTAINERS:
        mem = [number(row, f"{service}_mem_bytes") for row in samples]
        limit = max(number(row, f"{service}_mem_limit") for row in samples)
        quarter = max(1, len(mem) // 4)
        early = statistics.median(mem[quarter:2 * quarter])
        late = statistics.median(mem[-quarter:])
        growth = 100 * (late - early) / early if early else 0
        check(f"{service}: memory below limit", max(mem) < limit if limit else False,
              f"peak={max(mem)/1e6:.0f}MB limit={limit/1e6:.0f}MB")
        check(f"{service}: memory stable", growth <= 10,
              f"second-quarter={early/1e6:.0f}MB last-quarter={late/1e6:.0f}MB ({growth:+.1f}%)")
        oom = max(number(row, f"{service}_oom_kills") for row in samples)
        check(f"{service}: no OOM kills", oom == 0, str(int(oom)))

    duration = number(samples[-1], "elapsed_min")
    check("full release-soak window completed", duration >= 330,
          f"{duration:.1f} minutes")

    feed_counts = Counter(str(event.get("event") or "") for event in logs["feed"])
    bot_counts = Counter(str(event.get("event") or "") for event in logs["bot"])
    units = [event for event in logs["feed"] if event.get("event") == "dispatcher_unit_complete"]
    providers = Counter(str(event.get("provider") or event.get("source") or "unknown") for event in units)
    failures = [event for event in logs["feed"] if event.get("event") in {
        "dispatcher_unit_failed", "dispatcher_pipeline_failed", "job_misfired",
    }]
    check("dispatcher completed work", bool(units), f"{len(units)} units; {dict(providers)}")
    check("dispatcher had no internal failures", not failures, f"{len(failures)}")
    provider_text = " ".join(providers).casefold()
    for family in ("ats", "workday", "jobspy", "niche", "wellfound"):
        check(f"dispatcher exercised {family}", family in provider_text,
              str(dict(providers)))

    received = delta(samples, "bot", "bot_job_alerts_jobs_total")
    enqueued = delta(samples, "bot", "bot_alerts_enqueued_total")
    sent = delta(samples, "bot", "bot_alerts_sent_total")
    telegram_delivered = delta(
        samples, "bot", "bot_alerts_sent_total_telegram_delivered"
    )
    telegram_failed = delta(samples, "bot", "bot_alerts_sent_total_telegram_failed")
    synthetic_delivered = delta(
        samples, "bot", "bot_alerts_sent_total_synthetic_delivered"
    )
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
          bool(ready) and ready[-1] >= 3 and real[-1] >= 1 and synthetic[-1] >= 1,
          f"ready={ready[-1]:.0f} real={real[-1]:.0f} synthetic={synthetic[-1]:.0f}")
    check("matcher completed durable work", bool(terminal) and terminal[-1] > terminal[0],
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

    stale = feed_counts.get("delivery_stale_dropped", 0) + bot_counts.get("outbox_stale_dropped", 0)
    retries = delta(samples, "bot", "bot_send_retries_total")
    rate_limited = delta(samples, "bot", "bot_rate_limited_total")

    print(f"SOAK REPORT — {duration:.1f} minutes, {len(samples)} samples")
    failed = 0
    for name, passed, detail in checks:
        failed += not passed
        print(f"{'PASS' if passed else 'FAIL'}  {name}: {detail}")
    print("\nObserved pipeline counters")
    print(f"  intake={int(received)} enqueued={int(enqueued)} sends={int(sent)} "
          f"telegram_delivered={int(telegram_delivered)} "
          f"synthetic_delivered={int(synthetic_delivered)} "
          f"provider_requests={int(provider_requests)} provider_errors={int(provider_errors)}")
    print(f"  Telegram retries={int(retries)} rate_limits={int(rate_limited)} "
          f"abandoned={int(abandoned)} stale_drops={stale}")
    print(f"  feed events={dict(feed_counts.most_common(15))}")
    print(f"  bot events={dict(bot_counts.most_common(15))}")
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
