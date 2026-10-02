"""Five-minute resource snapshot: one structured log line that puts CPU cost next to the work.

Added 2026-10-01 to compare a full 24 hours of host graphs (steal, iowait, disk reads) with what
the feed was doing. Grafana's node graphs show that the box is busy but not WHY; the dispatcher
and archive now count their own thread CPU (`feed_work_unit_cpu_seconds_total`,
`feed_archive_cpu_seconds_total`), and this line summarizes those counters per window together
with the host counters, so one Loki query gives the whole picture:

    {container="pigeon_feed"} | json | event="resource_snapshot"

Every field is a number over the last window (cores = CPU seconds per wall second, so 0.50 is
half of one core). Linux only; on other systems the /proc fields are simply absent. Fail-open:
a snapshot error never affects the pipeline.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from src.config import Config, logger

_previous = None
_TOP_LANES = 8


def _host_cpu(path="/proc/stat"):
    with open(path, "r", encoding="ascii") as handle:
        fields = handle.readline().split()
    values = [int(value) for value in fields[1:9]] + [0] * 8
    user, nice, system, idle, iowait, irq, softirq, steal = values[:8]
    return {"total": sum(values[:8]), "busy": user + nice + system + irq + softirq,
            "iowait": iowait, "steal": steal}


def _disk(path="/proc/diskstats"):
    """Summed reads/writes of whole disks (partitions and virtual devices skipped)."""
    reads = read_sectors = writes = write_sectors = 0
    with open(path, "r", encoding="ascii") as handle:
        for line in handle:
            parts = line.split()
            if len(parts) < 10:
                continue
            name = parts[2]
            if name.startswith(("loop", "ram", "dm-", "zram", "sr")):
                continue
            if name[-1].isdigit() and not name.startswith("nvme"):
                continue                        # sda1, vda2 ... are partitions of sda/vda
            if name.startswith("nvme") and "p" in name[4:]:
                continue
            reads += int(parts[3])
            read_sectors += int(parts[5])
            writes += int(parts[7])
            write_sectors += int(parts[9])
    return {"reads": reads, "read_bytes": read_sectors * 512,
            "writes": writes, "write_bytes": write_sectors * 512}


def _process_memory(path="/proc/self/status"):
    out = {}
    with open(path, "r", encoding="ascii") as handle:
        for line in handle:
            if line.startswith(("VmRSS:", "VmSwap:")):
                key, value = line.split(":", 1)
                out[key] = int(value.split()[0]) * 1024
    return {"rss_mb": round(out.get("VmRSS", 0) / 1048576, 1),
            "swap_mb": round(out.get("VmSwap", 0) / 1048576, 1)}


def _vm(path="/proc/vmstat"):
    """Swap traffic and major page faults since boot. A major fault is a page the kernel had
    to read back from disk: high numbers with little swap-out mean memory thrashing."""
    wanted = {"pswpin": "swap_in", "pswpout": "swap_out", "pgmajfault": "major_faults"}
    out = {}
    with open(path, "r", encoding="ascii") as handle:
        for line in handle:
            name, _, value = line.partition(" ")
            if name in wanted:
                out[wanted[name]] = int(value)
    return out


def _process_io(path="/proc/self/io"):
    """Bytes this process really read from / wrote to storage (not served from the cache)."""
    out = {}
    with open(path, "r", encoding="ascii") as handle:
        for line in handle:
            name, _, value = line.partition(":")
            if name in ("read_bytes", "write_bytes"):
                out[name] = int(value)
    return out


def _sample():
    sample = {"t": time.monotonic(), "proc_cpu": sum(os.times()[:2])}
    for name, reader in (("host", _host_cpu), ("disk", _disk), ("vm", _vm),
                         ("io", _process_io)):
        try:
            sample[name] = reader()
        except Exception:
            sample[name] = None
    return sample


def _spool_bytes():
    root = Path(getattr(Config, "ARCHIVE_DIR", "data/archive"))       # every spool under it
    try:
        return sum(p.stat().st_size for p in root.rglob("*.jsonl.gz"))
    except Exception:
        return 0


def run_resource_snapshot():
    """Maintenance entry point (every 5 minutes). Always returns True: telemetry is best-effort."""
    global _previous
    try:
        from src import metrics
        current = _sample()
        previous, _previous = _previous, current
        fields = {"event": "resource_snapshot", "service": "Resources"}
        window = metrics.take_cpu_window()
        if previous is not None:
            seconds = max(1e-6, current["t"] - previous["t"])
            fields["window_s"] = round(seconds)
            fields["process_cpu_cores"] = round(
                (current["proc_cpu"] - previous["proc_cpu"]) / seconds, 3)
            if current["host"] and previous["host"]:
                span = max(1, current["host"]["total"] - previous["host"]["total"])
                for name in ("busy", "steal", "iowait"):
                    fields[f"host_{name}_pct"] = round(
                        100.0 * (current["host"][name] - previous["host"][name]) / span, 2)
            if current["disk"] and previous["disk"]:
                delta = {k: current["disk"][k] - previous["disk"][k] for k in current["disk"]}
                fields["disk_read_iops"] = round(delta["reads"] / seconds, 1)
                fields["disk_read_mb_s"] = round(delta["read_bytes"] / seconds / 1048576, 3)
                fields["disk_write_iops"] = round(delta["writes"] / seconds, 1)
                fields["disk_write_mb_s"] = round(delta["write_bytes"] / seconds / 1048576, 3)
            if current.get("vm") and previous.get("vm"):
                for name, label in (("swap_in", "swap_in_pages_s"),
                                    ("swap_out", "swap_out_pages_s"),
                                    ("major_faults", "major_faults_s")):
                    fields[label] = round(
                        (current["vm"].get(name, 0) - previous["vm"].get(name, 0)) / seconds, 1)
            if current.get("io") and previous.get("io"):
                for name, label in (("read_bytes", "process_read_mb_s"),
                                    ("write_bytes", "process_write_mb_s")):
                    fields[label] = round(
                        (current["io"].get(name, 0) - previous["io"].get(name, 0))
                        / seconds / 1048576, 3)
            top = sorted(window.items(), key=lambda item: item[1], reverse=True)[:_TOP_LANES]
            fields["top_cpu_cores"] = {name: round(value / seconds, 3) for name, value in top}
            fields["attributed_cpu_cores"] = round(sum(window.values()) / seconds, 3)
        try:
            fields.update(_process_memory())
        except Exception:
            pass
        try:
            from src.database.db import Database
            stats = Database().listings.stats()
            fields["listing_rows"] = stats["rows"]
            fields["archive_hash_rows"] = stats["archive_rows"]
            fields["listing_db_mb"] = round(stats["bytes"] / 1048576, 1)
            fields["listing_wal_mb"] = round(stats.get("wal_bytes", 0) / 1048576, 1)
            metrics.listing_memory_file_bytes.labels("db").set(stats["bytes"])
            metrics.listing_memory_file_bytes.labels("wal").set(stats.get("wal_bytes", 0))
        except Exception:
            pass
        fields["archive_spool_mb"] = round(_spool_bytes() / 1048576, 1)
        logger.info("Resource snapshot", extra=fields)
    except Exception:
        logger.exception("Resource snapshot failed", extra={
            "event": "resource_snapshot_failed", "service": "Resources"})
    return True
