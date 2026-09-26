import csv
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.soak import monitor, report


def _inspect(container):
    return ({"container_id": f"id-{container}", "container_running": True,
             "container_status": "running", "container_health": "healthy",
             "container_image_id": f"image-{container}"}, "")


def test_docker_permission_failure_is_missing_not_zero(monkeypatch):
    monkeypatch.setattr(monitor, "sh", lambda *args, **kwargs:
                        monitor.CommandResult(stderr="permission denied", returncode=1))
    values, error = monitor.docker_stats("pigeon_feed_soak")
    assert values == {}
    assert error.startswith("stats:exit_1")


@pytest.mark.parametrize("payload", ["", "{}", "not-json"])
def test_malformed_docker_stats_are_explicit(monkeypatch, payload):
    monkeypatch.setattr(monitor, "sh", lambda *args, **kwargs:
                        monitor.CommandResult(stdout=payload, returncode=0))
    values, error = monitor.docker_stats("pigeon_feed_soak")
    assert values == {}
    assert error.startswith("stats_parse:")


def test_missing_container_leaves_invalid_manifest(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor, "docker_inspect", lambda container: ({}, "inspect:missing"))
    with pytest.raises(monitor.EvidenceFailure):
        monitor.create_run(tmp_path, run_id="missing-container", hours=6, interval=30,
                           argv=["monitor"])
    manifest = json.loads((tmp_path / "missing-container" / "manifest.json").read_text())
    assert manifest["state"] == "invalid"
    assert manifest["monitor_exit_code"] == 1
    assert not (tmp_path / "missing-container" / "monitor.lock").exists()


def test_run_directory_and_writer_are_exclusive(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor, "docker_inspect", _inspect)
    monkeypatch.setattr(monitor, "_git_commit", lambda path: "commit")
    run_dir, lock, handle, _ = monitor.create_run(
        tmp_path, run_id="exclusive-run", hours=6, interval=30, argv=["monitor"])
    try:
        with pytest.raises(FileExistsError):
            monitor.create_run(tmp_path, run_id="exclusive-run", hours=6, interval=30,
                               argv=["monitor"])
        (run_dir / "samples.csv").open("x").close()
        with pytest.raises(FileExistsError):
            (run_dir / "samples.csv").open("x")
    finally:
        handle.close()
        lock.unlink(missing_ok=True)


def test_keyboard_interrupt_terminates_active_child(monkeypatch):
    class Child:
        returncode = None
        terminated = False

        def communicate(self, timeout=None):
            raise KeyboardInterrupt

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            self.returncode = -15

    child = Child()
    monkeypatch.setattr(monitor.subprocess, "Popen", lambda *args, **kwargs: child)
    with pytest.raises(KeyboardInterrupt):
        monitor.sh("docker", "stats")
    assert child.terminated


def test_failure_budget_allows_scattered_gaps_but_stops_three_consecutive():
    state = {}
    assert not monitor.failure_limit_reached(state, "docker", True)
    assert not monitor.failure_limit_reached(state, "docker", False)
    assert not monitor.failure_limit_reached(state, "docker", True)
    assert not monitor.failure_limit_reached(state, "docker", True)
    assert monitor.failure_limit_reached(state, "docker", True)


def _write_bundle(tmp_path, *, health=(200, "healthy"), state="complete"):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest = {
        "schema": "pigeon-release-soak/v2", "run_id": "run-123456",
        "state": state, "monitor_exit_code": 0, "single_writer": True,
        "sample_count": 2,
        "sample_interval_seconds": 30, "intended_duration_seconds": 60,
        "containers": {"feed": {"id": "feed-id"}, "bot": {"id": "bot-id"}},
        "artifacts": {"samples": "samples.csv", "feed_log": "feed.log",
                      "bot_log": "bot.log"},
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (run_dir / "feed.log").write_text("", encoding="utf-8")
    (run_dir / "bot.log").write_text("", encoding="utf-8")
    fields = ["run_id", "ts", "elapsed_min", "bot_health_http_status",
              "bot_health_status", "bot_health_error"]
    for service in ("feed", "bot"):
        fields.extend([f"{service}_container_id", f"{service}_container_running",
                       f"{service}_container_health", f"{service}_sample_ok"])
        fields.extend(f"{service}_{name}" for name in report.REQUIRED_RESOURCE_FIELDS)
    rows = []
    start = datetime(2026, 9, 25, tzinfo=timezone.utc)
    for index in range(2):
        row = {"run_id": "run-123456", "ts": (start + timedelta(seconds=30 * index)).isoformat(),
               "elapsed_min": str(index), "bot_health_http_status": str(health[0]),
               "bot_health_status": health[1], "bot_health_error": ""}
        for service, container_id in (("feed", "feed-id"), ("bot", "bot-id")):
            row.update({f"{service}_container_id": container_id,
                        f"{service}_container_running": "True",
                        f"{service}_container_health": "healthy",
                        f"{service}_sample_ok": "True"})
            for name in report.REQUIRED_RESOURCE_FIELDS:
                row[f"{service}_{name}"] = "0" if name.endswith("kills") else "1"
        rows.append(row)
    with (run_dir / "samples.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return run_dir


def test_report_retains_503_then_recovery_as_failed_runtime_evidence(tmp_path):
    run_dir = _write_bundle(tmp_path)
    rows = list(csv.DictReader((run_dir / "samples.csv").open(encoding="utf-8")))
    rows[0]["bot_health_http_status"] = "503"
    rows[0]["bot_health_status"] = "unhealthy"
    with (run_dir / "samples.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    result = report.evaluate(run_dir)
    health = next(item for item in result["checks"] if item[0] == "bot HTTP health stayed healthy")
    assert health[1] is False
    assert "unhealthy=1" in health[2]


def test_report_rejects_interrupted_manifest(tmp_path):
    run_dir = _write_bundle(tmp_path, state="invalid/interrupted")
    with pytest.raises(ValueError, match="did not complete"):
        report.validate_bundle(run_dir)


def test_age_gauges_report_the_worst_lane_not_a_sum(monkeypatch):
    """Release soak: 16,120 s "oldest due age" was the sum of 14 lane ages."""
    body = "\n".join([
        "# TYPE feed_queue_oldest_due_age_seconds gauge",
        'feed_queue_oldest_due_age_seconds{provider="a",lane="x"} 100.0',
        'feed_queue_oldest_due_age_seconds{provider="b",lane="y"} 700.0',
        'feed_queue_oldest_due_age_seconds{provider="c",lane="z"} 0.0',
        'feed_queue_units{provider="a",lane="x",state="runnable"} 3.0',
        'feed_queue_units{provider="b",lane="y",state="runnable"} 4.0',
    ])
    monkeypatch.setattr(monitor, "http_get", lambda url, timeout=5: (200, body, ""))
    values, error, status = monitor.metrics(
        "http://feed/metrics",
        ("feed_queue_oldest_due_age_seconds", "feed_queue_units"))
    assert (error, status) == ("", 200)
    assert values["feed_queue_oldest_due_age_seconds"] == 700.0
    assert values["feed_queue_units"] == 7.0
