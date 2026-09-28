"""What the running process actually resolved: the ON/OFF switches, and where each came from.

The gap this closes. A switch is flipped in the OCI Vault bundle, the deploy runs green, and
nothing anywhere says whether the new value reached the process. The health gate only proves
that `/metrics` answers — it returns 200 with every source enabled and with every source
disabled, so it cannot tell those two apart. The startup banner did print a summary, but only
to container stdout: that reaches Loki minutes later and never reaches the Action log at all.

Two consumers, one list:
  - `main.py` logs `config_snapshot` once at boot and publishes `feed_config_flag` gauges.
  - `.github/workflows/deploy.yml` reads those gauges off the LIVE process, over the same
    `127.0.0.1:9109/metrics` the health gate already curls, and prints them in the Action log.

Reading the gauges rather than re-resolving the config is deliberate. `docker compose exec`
would start a SECOND process, which re-reads Vault and would therefore report whatever Vault
holds right now — not what the running worker holds. Those differ in exactly the case that
matters: a Vault edit made after the container started. The gauges can only come from the live
process, so they cannot lie about it.

Scope is switches ONLY. Tuning constants are deliberately absent: `docs/configuration.md`
promises that the value in git is the value that is running, so a constant cannot differ
between one host and the next and there is nothing to report. Secrets are never reported, not
even as a length or a fingerprint — this text is printed into a CI log.
"""
import os
from typing import List, Tuple

from src.config import Config, VAULT_KEYS

# Every source is TWO switches — run it at all, and mark its jobs pushable — and neither one
# means much without the other, so they are listed as a pair. `ATS_INGESTER_ENABLED=1` with
# `ATS_DELIVER=0` is a deliberate, supported state (build the corpus, push nothing), which is
# precisely why both have to be visible.
SOURCE_SWITCHES: Tuple[Tuple[str, str], ...] = (
    ("ATS_INGESTER_ENABLED", "ATS_DELIVER"),
    ("WORKDAY_ENABLED", "WORKDAY_DELIVER"),
    ("NICHE_ENABLED", "NICHE_DELIVER"),
    # JOBSPY covers Indeed, LinkedIn AND Naukri. Naukri lost its own pair 2026-08-08 when it
    # moved off the headed browser and into this tier.
    ("JOBSPY_ENABLED", "JOBSPY_DELIVER"),
    ("WELLFOUND_ENABLED", "WELLFOUND_DELIVER"),
)

# The switches that are not a source pair. RSS has no deliver flag (it feeds enrichment, not
# delivery); DELIVERY_ENABLED is the global kill switch above all the per-source ones.
OTHER_SWITCHES: Tuple[str, ...] = (
    "RSS_ENABLED",
    "DELIVERY_ENABLED",
    "CAPACITY_ALERT_ENABLED",
    "FRESH_MODE",
    "REGISTRY_ALLOW_COLD_RECOVERY",
    "WELLFOUND_FETCH_ONLY",
    # Test/measurement escape hatch for residential networks. Production leaves this OFF so
    # LinkedIn/Naukri never burn the OCI datacenter IP when the phone routes are unavailable.
    "JOBSPY_ALLOW_DIRECT",
    # Dispatcher kill switches (2026-09-27 capacity work). Each defaults ON; turning one OFF in
    # Vault + restart restores the previous behaviour without a redeploy.
    "DISPATCH_FETCH_ERROR_BACKOFF",
    "DISPATCH_LEVER_PAGED",
    # Adaptive (AIMD) rate inside each (phone, board) budget. OFF = every pair runs at its full
    # budget. The two string modes DISPATCH_PHONE_BUDGET_MODE and WELLFOUND_ROUTE are not ON/OFF
    # switches and are logged in the dispatcher_started event instead.
    "PHONE_RATE_ADAPTIVE",
    # NAUKRI_HEADLESS was removed 2026-08-08 with the headed-browser Naukri source. There is no
    # browser left to run headed or headless.
)


def origin(name: str) -> str:
    """Which layer supplied this value: `vault`, `env`, or `default`.

    This is the field that answers the real question. `vault` appears only when
    `load_oci_secrets()` actually injected that key on this boot, so it is proof the bundle was
    read — not an assumption that it was.

    `env` means the process environment carried it without Vault. On the server that is a trap
    worth seeing: `compose.yaml` passes only four variables into the container, so a switch
    written into the box's `.env` never arrives and this would read `default` instead.
    """
    if name in VAULT_KEYS:
        return "vault"
    if os.getenv(name) is not None:
        return "env"
    return "default"


def switch_rows() -> List[Tuple[str, bool, str]]:
    """Every switch as `(name, is_on, origin)`, in reading order.

    DEVELOPMENT_MODE comes first because everything below it depends on that answer: it decides
    whether Vault is read at all and whether the `*_DEV` credentials are selected. It is the one
    row not taken from `Config` — it is consumed at import time, before the class exists.
    """
    dev_raw = os.getenv("DEVELOPMENT_MODE")
    rows: List[Tuple[str, bool, str]] = [
        ("DEVELOPMENT_MODE", dev_raw == "1", "env" if dev_raw is not None else "default"),
    ]
    for enabled, deliver in SOURCE_SWITCHES:
        rows.append((enabled, bool(getattr(Config, enabled, False)), origin(enabled)))
        rows.append((deliver, bool(getattr(Config, deliver, False)), origin(deliver)))
    for name in OTHER_SWITCHES:
        rows.append((name, bool(getattr(Config, name, False)), origin(name)))
    return rows


def render_text(rows: List[Tuple[str, bool, str]] = None) -> str:
    """The boot banner. Same rows the gauges carry, so the log and Grafana cannot disagree."""
    rows = switch_rows() if rows is None else rows
    width = max((len(n) for n, _, _ in rows), default=24)
    on_count = sum(1 for _, on, _ in rows if on)
    # ASCII only: this is print()ed at boot, and a dev box with a non-UTF-8 console would
    # raise UnicodeEncodeError on the banner before the scheduler ever starts.
    out = ["=" * 62,
           f"PigeonFeed worker - resolved switches "
           f"({on_count} on / {len(rows) - on_count} off)",
           "=" * 62]
    out += [f"  {name:<{width}}  {'ON ' if on else 'off'}   ({src})" for name, on, src in rows]
    out.append("=" * 62)
    return "\n".join(out)


if __name__ == "__main__":       # `python -m src.config_report` — a local sanity check
    print(render_text())
