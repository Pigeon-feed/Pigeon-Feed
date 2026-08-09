"""Turn a soak into a verdict, against thresholds agreed BEFORE the run.

Without this a soak is five hours of logs nobody reads. Every check below is either PASS or FAIL
on a number, so the run cannot be talked into looking fine.

    python tests/soak/report.py                 # reads soak_samples.csv + docker logs

Deliberately NOT checked: absolute CPU timings. This runs native amd64 while the server is
Ampere arm64, so those numbers are not comparable and pretending otherwise would be worse than
not measuring them.
"""
import argparse
import csv
import json
import statistics
import subprocess
from collections import Counter, defaultdict

CONTAINER = "pigeon_feed_soak"


def load_samples(path):
    with open(path, encoding="utf-8") as f:
        return [r for r in csv.DictReader(f)]


def load_events(container, since):
    raw = subprocess.run(["docker", "logs", "--since", since, container],
                         capture_output=True, text=True, timeout=180)
    out = []
    for line in (raw.stdout + raw.stderr).splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def num(row, key, default=0.0):
    try:
        return float(row.get(key) or default)
    except (TypeError, ValueError):
        return default


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", default="soak_samples.csv")
    ap.add_argument("--since", default="6h")
    ap.add_argument("--warmup-min", type=float, default=0.0,
                    help="Ignore the first N minutes of SAMPLES. Use it when the run started "
                         "from a known-dirty state, and say so in the write-up -- an exclusion "
                         "that is printed is honest, one that is applied quietly is not.")
    a = ap.parse_args()

    S = load_samples(a.samples)
    E = load_events(CONTAINER, a.since)
    if a.warmup_min:
        before = len(S)
        S = [r for r in S if num(r, "elapsed_min") >= a.warmup_min]
        print(f"  [warm-up] ignoring the first {a.warmup_min:.0f} min of samples "
              f"({before - len(S)} of {before} dropped). Log-derived checks below still cover "
              f"the WHOLE run -- read them with that start state in mind.")
    if not S:
        print("no samples")
        return 1

    checks = []

    def check(name, ok, detail):
        checks.append((name, bool(ok), detail))

    # ---------------------------------------------------------------- memory
    mem = [num(r, "mem_bytes") for r in S if num(r, "mem_bytes")]
    dur_min = num(S[-1], "elapsed_min")
    if mem:
        # Compare the LAST quarter against the second quarter, not against the very start --
        # the first minutes are model load and cold caches, which are not a leak.
        q = max(1, len(mem) // 4)
        early, late = statistics.median(mem[q:2 * q]), statistics.median(mem[-q:])
        growth = 100 * (late - early) / early if early else 0
        check("memory flat (last quarter vs second quarter, <=10%)", growth <= 10,
              f"{early/1e6:.0f}MB -> {late/1e6:.0f}MB  ({growth:+.1f}%)  peak "
              f"{max(mem)/1e6:.0f}MB of {num(S[-1],'mem_limit')/1e6:.0f}MB")

    swap = [num(r, "swap_bytes") for r in S]
    if any(swap):
        check("swap stayed modest (<512MB)", max(swap) < 512e6,
              f"peak {max(swap)/1e6:.0f}MB")
    else:
        check("swap unused", True, "0MB -- the box never needed it")

    oom = max((num(r, "oom_kills") for r in S), default=0)
    check("no OOM kills", oom == 0, f"{int(oom)}")

    # Stall time is the real memory-pressure signal on a swapping box.
    pres = [num(r, "mem_pressure_total_us") for r in S if num(r, "mem_pressure_total_us")]
    if pres:
        stalled_s = (max(pres) - min(pres)) / 1e6
        pct = 100 * stalled_s / (dur_min * 60) if dur_min else 0
        check("memory stall under 1% of wall clock", pct < 1.0,
              f"{stalled_s:.1f}s stalled over {dur_min:.0f}min ({pct:.2f}%)")

    # ---------------------------------------------------------------- scheduler
    misfires = [e for e in E if "misfire" in str(e.get("message", "")).lower()
                or e.get("event") == "job_misfired"]
    check("no scheduler misfires", not misfires, f"{len(misfires)}")

    # ---------------------------------------------------------------- sources
    ticks = [e for e in E if e.get("event") == "jobspy_tick_complete"]
    niche = [e for e in E if e.get("event") in ("niche_tick_complete", "source_run_complete")
             and e.get("source") == "niche"]
    runs = [e for e in E if e.get("event") == "source_run_complete"]

    verdicts = Counter()
    per_site_blocked = Counter()
    naukri_rate, deferred, timeboxed = [], [], 0
    for t in ticks:
        for site, d in (t.get("per_site") or {}).items():
            per_site_blocked[site] += int(d.get("blocked") or 0)
        deferred.append(int(t.get("proxied_deferred") or 0))
        for p in (t.get("proxies") or []):
            r = (p.get("site_rate_1h") or {}).get("naukri")
            if r:
                naukri_rate.append(int(r))
    for e in E:
        if e.get("event") == "jobspy_target_verdict" and e.get("verdict"):
            verdicts[e["verdict"]] += 1
    timeboxed = sum(1 for e in E if e.get("event") == "jobspy_tick_timeboxed")

    check("jobspy ticked", len(ticks) > 0, f"{len(ticks)} ticks")
    check("niche ran", len(niche) > 0, f"{len(niche)} runs")
    check("no BROKEN verdicts", verdicts.get("broken", 0) == 0,
          f"{dict(verdicts) or 'no per-target verdict events in logs'}")
    check("no naukri blocks", per_site_blocked.get("naukri", 0) == 0,
          f"blocks per site: {dict(per_site_blocked) or 'none'}")
    if naukri_rate:
        check("naukri stayed well under the hourly cap (<=150)", max(naukri_rate) <= 150,
              f"peak site_rate_1h {max(naukri_rate)}")

    site_bench = [e for e in E if e.get("event") == "proxy_site_benched"]
    dev_bench = [e for e in E if e.get("event") == "proxy_benched"]
    # A phone that is switched off SHOULD be benched device-wide, repeatedly -- that is the
    # error path working, not a defect. The question worth asking is whether a phone was taken
    # off every board because of a BLOCK, which is the regression the per-board scoping fixed.
    wrongly = [e for e in dev_bench if e.get("outcome") == "blocked"]
    dead = sorted({e.get("proxy") for e in dev_bench if e.get("outcome") == "error"})
    check("no phone benched device-wide by a BLOCK", not wrongly,
          f"{len(wrongly)} block-benches; {len(dev_bench)} transport-benches on {dead or 'none'} "
          f"(a dead phone benched repeatedly is correct); "
          f"{len(site_bench)} per-board benches")

    alerts = [e for e in E if e.get("event") in
              ("admin_alert_failed", "jobspy_site_blocked", "scraper_broken")]
    check("no admin alerts raised", not alerts, f"{len(alerts)}")

    # ---------------------------------------------------------------- throughput
    written = sum(int(e.get("written") or 0) for e in runs)
    delivered = sum(int(e.get("delivered") or 0) for e in E
                    if e.get("event") == "delivery_run_complete")
    check("jobs were written", written > 0, f"{written} written")
    conn_err = sum(1 for e in E if "Bot job-alert error" in str(e.get("message", "")))
    check("jobs were delivered", delivered > 0,
          f"{delivered} delivered"
          + (f"  -- {conn_err} ConnectionErrors to the bot: check BOT_SERVICE_URL points at the "
             f"HOST, not the container" if conn_err else ""))

    if deferred:
        # Rising deferral means the queue is losing ground -- the freshness promise erodes
        # quietly long before anything errors.
        h = len(deferred) // 2 or 1
        first, second = statistics.mean(deferred[:h]), statistics.mean(deferred[h:])
        check("backlog not growing", second <= first * 1.25 + 1,
              f"proxied_deferred mean {first:.1f} -> {second:.1f}")
    check("clock was not the limiter", timeboxed == 0, f"{timeboxed} timeboxed ticks")

    # ---------------------------------------------------------------- output
    width = max(len(n) for n, _, _ in checks) + 2
    print(f"\n{'='*84}\n  SOAK REPORT  --  {dur_min:.0f} minutes, {len(S)} samples, "
          f"{len(E)} log events\n{'='*84}")
    failed = 0
    for name, ok, detail in checks:
        if not ok:
            failed += 1
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<{width}} {detail}")
    print(f"{'='*84}")
    print(f"  {len(checks)-failed}/{len(checks)} passed"
          + ("" if not failed else f"   -- {failed} FAILED, read those before drawing conclusions"))
    print("\n  Not measured on purpose: absolute CPU timings. This ran native amd64 and the "
          "server is\n  Ampere arm64, so those numbers would not transfer.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
