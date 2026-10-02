"""The 5-minute resource_snapshot log and the per-lane CPU window it summarizes (2026-10-01)."""
from src import metrics
from src import resource_snapshot as snap


def test_cpu_window_accumulates_and_resets():
    metrics.take_cpu_window()
    metrics.add_unit_cpu("lever.co", "ats", "fetch", 0.5)
    metrics.add_unit_cpu("lever.co", "ats", "fetch", 0.25)
    metrics.add_unit_cpu("naukri.com", "phone", "ingest", 1.0)
    assert metrics.take_cpu_window() == {"lever.co/ats/fetch": 0.75,
                                         "naukri.com/phone/ingest": 1.0}
    assert metrics.take_cpu_window() == {}


def test_cpu_counter_is_exported():
    counter = metrics.work_unit_cpu_seconds.labels(provider="x", lane="y", phase="fetch")
    before = counter._value.get()
    metrics.add_unit_cpu("x", "y", "fetch", 2.0)
    assert counter._value.get() == before + 2.0


def test_snapshot_logs_host_disk_process_and_top_lanes(monkeypatch, mock_db):
    samples = iter([
        {"t": 0.0, "proc_cpu": 10.0,
         "host": {"total": 1000, "busy": 100, "iowait": 10, "steal": 50},
         "disk": {"reads": 0, "read_bytes": 0, "writes": 0, "write_bytes": 0},
         "vm": {"swap_in": 100, "swap_out": 10, "major_faults": 0},
         "io": {"read_bytes": 0, "write_bytes": 0}},
        {"t": 300.0, "proc_cpu": 160.0,
         "host": {"total": 2000, "busy": 500, "iowait": 60, "steal": 250},
         "disk": {"reads": 3000, "read_bytes": 300 * 1048576, "writes": 600,
                  "write_bytes": 30 * 1048576},
         "vm": {"swap_in": 30100, "swap_out": 310, "major_faults": 6000},
         "io": {"read_bytes": 150 * 1048576, "write_bytes": 15 * 1048576}},
    ])
    monkeypatch.setattr(snap, "_sample", lambda: next(samples))
    monkeypatch.setattr(snap, "_previous", None)
    logged = []
    monkeypatch.setattr(snap.logger, "info", lambda msg, extra=None: logged.append(extra))
    assert snap.run_resource_snapshot() is True
    metrics.take_cpu_window()
    metrics.add_unit_cpu("lever.co", "ats", "fetch", 30.0)
    assert snap.run_resource_snapshot() is True
    line = logged[-1]
    assert line["event"] == "resource_snapshot"
    assert line["process_cpu_cores"] == 0.5
    assert line["host_busy_pct"] == 40.0 and line["host_steal_pct"] == 20.0
    assert line["host_iowait_pct"] == 5.0
    assert line["disk_read_iops"] == 10.0 and line["disk_read_mb_s"] == 1.0
    assert line["top_cpu_cores"] == {"lever.co/ats/fetch": 0.1}
    # The disk-read question: thrashing shows as swap-in and major faults; the feed's own share
    # of the disk reads is process_read_mb_s (here half of the host's 1.0 MB/s).
    assert line["swap_in_pages_s"] == 100.0 and line["swap_out_pages_s"] == 1.0
    assert line["major_faults_s"] == 20.0
    assert line["process_read_mb_s"] == 0.5 and line["process_write_mb_s"] == 0.05
    assert "listing_rows" in line and "listing_db_mb" in line


def test_snapshot_never_raises(monkeypatch):
    def broken():
        raise RuntimeError("boom")
    monkeypatch.setattr(snap, "_sample", broken)
    assert snap.run_resource_snapshot() is True


def test_proc_readers_parse_linux_formats(tmp_path):
    stat = tmp_path / "stat"
    stat.write_text("cpu  100 5 50 800 20 3 2 30 0 0\ncpu0 1 1 1 1 1 1 1 1\n", encoding="ascii")
    assert snap._host_cpu(str(stat)) == {"total": 1010, "busy": 160, "iowait": 20, "steal": 30}
    disk = tmp_path / "diskstats"
    disk.write_text(
        "   8       0 sda 100 0 2048 0 50 0 1024 0 0 0 0\n"
        "   8       1 sda1 99 0 2000 0 49 0 1000 0 0 0 0\n"
        "   7       0 loop0 5 0 10 0 0 0 0 0 0 0 0\n", encoding="ascii")
    assert snap._disk(str(disk)) == {"reads": 100, "read_bytes": 2048 * 512,
                                     "writes": 50, "write_bytes": 1024 * 512}


def test_vmstat_and_process_io_readers(tmp_path):
    vm = tmp_path / "vmstat"
    vm.write_text("nr_free_pages 100\npswpin 42\npswpout 7\npgmajfault 900\n", encoding="ascii")
    assert snap._vm(str(vm)) == {"swap_in": 42, "swap_out": 7, "major_faults": 900}
    io = tmp_path / "io"
    io.write_text("rchar: 5\nwchar: 6\nread_bytes: 4096\nwrite_bytes: 8192\n", encoding="ascii")
    assert snap._process_io(str(io)) == {"read_bytes": 4096, "write_bytes": 8192}
