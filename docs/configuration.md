# Configuration reference

All configuration lives in [`src/config.py`](../src/config.py) as the `Config` class, split
into two kinds:

| Kind | Where | What |
|---|---|---|
| **Environment** | `.env` in dev, OCI Vault in prod | Secrets, per-host addresses, and the ON/OFF switches. |
| **Constant** | plain Python in `src/config.py` | Everything else: batch sizes, intervals, caps, thresholds. |

**The rule:** if it differs between one deployment and the next, it is an environment
variable. If it describes how the code behaves, it is a constant.

That means a tuning value is changed by editing `src/config.py` and deploying, the same as any
other code change — not by editing an env file. Two reasons:

1. **The value in git is the value that is running.** A constant cannot be silently overridden.
   This was a real problem: `.env` and the Vault bundle pinned the old board pacing, so editing
   the defaults in `config.py` changed nothing in production, and nothing said so.
2. **Tuning values are code-level detail.** A batch size or a poll interval is meaningless
   without the code around it, so it belongs next to that code and goes through review.

**The switches stay in the environment** because they are the mechanism for running different
sources on different servers — see
[source-pacing-and-server-split](./archive/source-pacing-and-server-split.md).

**The single most important rule: every ingestion and delivery capability is gated OFF by
default.** A fresh boot fetches nothing and delivers nothing until you flip the specific flags.

---

# Environment variables

These are the only names read from the environment.

## Global mode

| Var | Default | Meaning |
|---|---|---|
| `DEVELOPMENT_MODE` | unset (prod) | `1` selects the `*_DEV` credential variants and **skips the OCI Vault load**. |
| `OCI_SECRET_ID` | unset | OCID of the Vault bundle the prod box self-hydrates from at boot. Empty → skip. |
| `LOG_LEVEL` | `INFO` | Set `DEBUG` to emit the per-item debug logs. |

## Deployment

Per-host paths and ports. These genuinely differ between machines.

| Var | Default | Meaning |
|---|---|---|
| `REGISTRY_DB_PATH` | `data/registry.db` | Local SQLite: board catalog, live polling state, and the listing queue. **Must live on a Docker volume in prod** or a redeploy wipes it. |
| `LISTING_DB_PATH` | `data/listings.db` | Local SQLite listing memory (was Atlas `source_listings` + `seen_jobs`). Same volume as the registry; losing it re-fetches descriptions for every open listing. |
| `ARCHIVE_DIR` | `data/archive` | Spool for archive files waiting for upload, and the temporary backup copy. On the volume, so a restart loses no archived row. |
| `REGISTRY_ALLOW_COLD_RECOVERY` | `0` in prod, `1` in dev | One-shot authorization for rebuilding a truly empty production registry. Routine deploys must leave it off. |
| `METRICS_PORT` | `9109` | Prometheus `/metrics` port that Alloy scrapes. |

## Source switches

Each source has `*_ENABLED` (run its scheduled job at all) and `*_DELIVER` (mark its ingested
jobs as deliverable). **Both default OFF.** A source can run ingest-only (`*_ENABLED=1`,
`*_DELIVER=0`) to build the corpus without pushing to users.

| Source | Enable | Deliver | Notes |
|---|---|---|---|
| ATS (Greenhouse/Lever/Ashby/SmartRecruiters/Workable/Breezy/…) | `ATS_INGESTER_ENABLED` | `ATS_DELIVER` | Registry-backed continuous listing/detail lanes. |
| Workday | `WORKDAY_ENABLED` | `WORKDAY_DELIVER` | Registry-backed continuous listing/detail lanes. |
| Niche (Unstop/Cutshort/Internshala) | `NICHE_ENABLED` | `NICHE_DELIVER` | Durable continuous scan lanes. See [niche-adapter](./niche-adapter.md). |
| JobSpy (Indeed/LinkedIn/Naukri) | `JOBSPY_ENABLED` | `JOBSPY_DELIVER` | One switch, three sites. **LinkedIn and Naukri both use our own clients**, not the library — see [linkedin-adapter](./archive/linkedin-adapter.md) and [sources-and-adapters](./sources-and-adapters.md). Only Indeed still calls jobspy. A proxy is required for LinkedIn/Naukri unless `JOBSPY_ALLOW_DIRECT=1`. |
| Wellfound (browserless) | `WELLFOUND_ENABLED` | `WELLFOUND_DELIVER` | Durable `curl_cffi` broad/residual scans. `WELLFOUND_FETCH_ONLY=1` validates transport without Mongo writes. Server IP by default (`WELLFOUND_ROUTE=phone` moves it to the phones); off by default. |
| RSS / Google-Alerts | `RSS_ENABLED` (default **`1`**) | n/a | The one source ON by default. |

Other switches:

| Var | Default | Meaning |
|---|---|---|
| `DELIVERY_ENABLED` | `0` | Global kill switch for the delivery worker, the single component that pushes to the bot. On a multi-server split, exactly one server sets this. |
| `FRESH_MODE` | `1` | Scheduled runs fetch shallow. Set `0` for a one-off deep backfill. |
| `CAPACITY_ALERT_ENABLED` | `1` | Atlas storage projection alert (admin-only). |
| `WELLFOUND_FETCH_ONLY` | `0` | Fetch and complete durable Wellfound scans without pipeline/Mongo ingestion. Ignored for ingestion when `WELLFOUND_ENABLED=1`. |
| `ARCHIVE_ENABLED` | `0` | Keep every fetched listing (India, foreign, stale, rejected) as hourly `.jsonl.gz` files in OCI Object Storage. Needs `OCI_BUCKET_NAME` and the bucket policy. See [listing memory and archive](listing-memory-and-archive.md). |
| `LISTING_BACKUP_ENABLED` | `1` | Daily copy of the SQLite listing memory to the same bucket. ON by default (the file is the only copy of the listing memory); skipped in development mode. |

`NAUKRI_ENABLED`, `NAUKRI_DELIVER` and `NAUKRI_HEADLESS` were **removed 2026-08-08**. Naukri is no
longer a browser source of its own; it is gated by `JOBSPY_ENABLED` / `JOBSPY_DELIVER`. Two
Naukri-specific tunables live in code rather than the environment, because both are measured
properties of the board and not deployment choices: `NAUKRI_PACE_SECONDS` (1.2) and
`NAUKRI_TIMEOUT_SECONDS` (30). There is deliberately no `NAUKRI_DETAIL_*` — this source has no
second stage.

## Checking what is actually on

Setting a switch and *knowing it took effect* are two different things. The deploy health gate
only proves the process answers `/metrics` — it returns 200 with every source enabled and with
every source disabled, so a switch that never arrived looks exactly like a healthy deploy.

Every switch is therefore reported with its value **and the layer that supplied it**, built
once by [`src/config_report.py`](../src/config_report.py) and published two ways:

| Where | What it shows |
|---|---|
| The **deploy Action log**, printed the moment the health gate passes | The full switch table, read back off the live process |
| The `feed_config_flag{flag,origin}` gauge on `/metrics` | The same table, for Grafana and for Loki-free checking at any time |

```
──────── resolved switches (read from the LIVE process) ────────
  ATS_DELIVER              ON   (vault)
  ATS_INGESTER_ENABLED     ON   (vault)
  JOBSPY_ENABLED           off  (default)
  NICHE_DELIVER            ON   (vault)
  NICHE_ENABLED            ON   (vault)
  ...
```

`origin` is the field that answers the real question:

| Value | Meaning |
|---|---|
| `vault` | `load_oci_secrets()` genuinely injected this key on this boot. Proof the bundle was read. |
| `env` | The container environment carried it without Vault. |
| `default` | Nothing set it, so the default in `config.py` applies. |

### The Grafana panel

`feed_config_flag` is the only metric that answers "is niche on?" directly. Every other metric
answers it by **absence**, and an absent series is indistinguishable from a source that is
enabled but silently producing nothing — the exact failure this codebase keeps meeting. An OFF
switch is published as a real `0`, never omitted.

Add this to `build_overview()` in `grafana/build_dashboards.py` and register it in a row the
same way as its neighbours:

```python
SWITCH_MAP = [{"type": "value", "options": {
    "0": {"text": "OFF", "color": RED, "index": 0},
    "1": {"text": "ON",  "color": GREEN, "index": 1}}}]

A(table(NN, "Switches — what this deploy actually turned on",
        [q("feed_config_flag", None, instant=True, fmt="table")],
        desc="Published once at boot by src/config_report.py. OFF is a real 0, not an absent "
             "series, so 'nobody enabled it' and 'enabled but silently producing nothing' stop "
             "looking the same. `origin` says which layer supplied the value: vault = the OCI "
             "bundle injected it on this boot, env = the container environment, default = "
             "nothing set it. After a Vault edit, a switch still reading `default` never "
             "arrived.",
        unit="none", mappings=SWITCH_MAP,
        thr=thresholds((None, RED), (1, GREEN)),
        transforms=[{"id": "organize", "options": {
            "excludeByName": {"Time": True, "__name__": True, "job": True, "instance": True},
            "renameByName": {"flag": "Switch", "origin": "Set by", "Value": "State"}}}]))
```

Useful queries on their own:

| Query | Answers |
|---|---|
| `feed_config_flag == 1` | Everything that is on |
| `feed_config_flag{flag=~".*_ENABLED"} == 0` | Which sources are off |
| `feed_config_flag{origin="default"}` | Switches nothing has ever set — a Vault edit that failed to arrive shows up here |
| `changes(feed_config_flag[24h]) > 0` | A switch whose value changed across a restart |

### Why the Action reads gauges, not a fresh config

The Action step renders the **gauges**, not a freshly resolved config, and that distinction
matters. Running `docker compose exec … python -m src.config_report` would start a *second*
process, which re-reads Vault and reports what Vault holds **now** — not what the running
worker loaded at boot. Those two differ in exactly the case worth catching: a Vault edit made
after the container started.

> **Trap: the box's `.env` cannot carry a switch.** `compose.yaml` passes only four variables
> into the container (`OCI_SECRET_ID`, `DEVELOPMENT_MODE`, `METRICS_PORT`, `REGISTRY_DB_PATH`).
> A switch written into the `.env` on the server never reaches the process and the report will
> read `default`. **Switches must go in the Vault bundle.**

A switch still needs a redeploy to change: `main.py` decides which sources to schedule once at
boot. Runtime flag flipping was considered and deliberately not built — switches change rarely,
and a source that fails already degrades and alerts on its own.

## Secrets

Never committed. In dev they come from `.env` (git-ignored); in prod the box self-hydrates
from OCI Vault at boot via `load_oci_secrets()`:

- `DEVELOPMENT_MODE=1` → skip Vault entirely, use local env.
- Otherwise read `OCI_SECRET_ID`, fetch the bundle with an **Instance Principal signer** (no
  keys on disk), base64-decode, parse as JSON **or** `KEY=VALUE`, and inject into `os.environ`.
- On any failure it logs and **falls back to local env** rather than crashing.

Each has a `*_DEV` variant selected when `DEVELOPMENT_MODE=1`:

`GROQ_API_KEYS`, `GEMINI_API_KEYS`, `GEMINI_API_KEY_DIGEST`,
`GEMINI_API_KEY_FINAL_SUMMARIZER`, `MONGO_URI`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`,
`BOT_SERVICE_URL`, `WORKER_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY`, `PIGEON_CLAW_API_URL`,
`PIGEON_CLAW_API_KEY`, `JOBSPY_PROXIES`.

Required by `Config.validate()` at startup: `GROQ_API_KEYS`, `MONGO_URI`, `TELEGRAM_CHAT_ID`,
`TELEGRAM_BOT_TOKEN`. Missing any of these aborts the boot.

`LOKI_URL` / `LOKI_USER` / `LOKI_PASSWORD` and the `PROM_*` equivalents are read by
[`config.alloy`](../config.alloy), not by Python, so they live in `.env` on the host.

> Related: [ci-cd-and-deploy](./ci-cd-and-deploy.md) explains how `OCI_SECRET_ID` and
> `DEVELOPMENT_MODE=0` are injected through the SSH deploy step.

---

# Constants

Edit these in [`src/config.py`](../src/config.py) and deploy. Section numbers match the file.

## 4. Delivery and freshness

| Name | Value | Meaning |
|---|---|---|
| `MAX_DELIVER_AGE_HOURS` | `24` | Only jobs posted within this window are ever pushed. Older jobs are still stored for dedup and corpus, so a deep backfill cannot spam users. |
| `DELIVERY_MAX_PER_RUN` | `200` | Batch cap per delivery tick. |
| `DELIVERY_PACE_SECONDS` | `0.2` | Sleep between posts, to pace the bot. |

## 5. Source pacing

Structured production acquisition is continuous and durable. These fixed envelopes are safety
contracts, not job-volume limiters. Tick/batch constants below remain only for the manual harness
and `DISPATCHER_ENABLED=0` rollback.

| Name | Value | Meaning |
|---|---|---|
| `DISPATCHER_ENABLED` | `True` | Use the continuous dispatcher; false is an explicit legacy/manual rollback. |
| `DISPATCH_MAX_REQUESTS` / `DISPATCH_RESULT_HANDOFF` | `32` / `2` | Global request ceiling and fetched-result handoff size. |
| `DISPATCH_DECODED_BYTES` | `32 MiB` | Shared decoded-result reservation until the single writer finishes. |
| `DISPATCH_ASHBY_DECODED_BYTES` | `8 MiB` | Reservation and hard decoded limit of one streamed Ashby board visit (was the whole 32 MiB, which starved the ATS lane). |
| `DISPATCH_LANE_BYTE_WAITERS` / `DISPATCH_BYTE_HOLD_AFTER_S` | `2` / `2.0` | Units short of bytes wait beside their lane so it keeps claiming work; after the delay the oldest waiter gets bytes held free for it. |
| Per buffered HTTP response | `8 MiB` | Fixed A24 ceiling in code. Page-cap hits retry a smaller cursor page; unpageable Ashby streams with a 2 MiB per-posting ceiling. |
| `DISPATCH_DIRECT_REQUESTS_PER_SECOND` | `5.95` | Direct-route planning envelope with reserve. |
| `DISPATCH_GLOBAL_START_GAP_S` / `DISPATCH_HOST_START_GAP_S` | `0.05` / `0.25` | Minimum global and direct-host request-start gaps. |
| `DISPATCH_ATS_HOST_INFLIGHT` / `DISPATCH_LEVER_HOST_INFLIGHT` | `4` / `2` | Per-vendor ATS in-flight ceilings. |
| `DISPATCH_WORKDAY_TENANT_INFLIGHT` / `DISPATCH_AGGREGATOR_HOST_INFLIGHT` | `1` / `2` | Workday tenant and direct aggregator ceilings. |
| `WELLFOUND_START_GAP_S` | `30` | One browserless Wellfound page start per 30 seconds; one request in flight. |
| `PHONE_BOARD_HOURLY_BUDGET` | `{"linkedin": 404, "naukri": 71, "wellfound": 120}` | Hourly starts ONE phone may spend on ONE board. Each budget is independent: one board's traffic never takes another board's budget. Only the physical rules are shared per phone (one request in flight, the `JOBSPY_PROXY_PACE_SECONDS` start gap). LinkedIn 404: LinkedIn refuses bursts (the gap handles that) and no hourly wall has been measured, so this keeps what LinkedIn had before until its limit is measured; split into search/detail by observed detail debt with the search floor. Naukri 71: production needs ~41/h per phone and trouble started above ~1,200/h on one IP; `PROXY_SITE_HOURLY_CAP` 300/h still applies. Wellfound 120: one start per 30 s, used only with `WELLFOUND_ROUTE=phone`. 0 or no entry = no phone starts for that board. Plain constant (not env), like `PROXY_SITE_HOURLY_CAP`. |
| `PHONE_BUDGET_BURST_S` | `300` | A (phone, board) bucket holds at most 5 minutes of its hourly rate, so an idle phone cannot fire a whole hour at once. A rolling-hour ledger makes the rate a hard hourly ceiling. |
| `PHONE_RATE_BLOCK_FACTOR` / `PHONE_RATE_ERROR_FACTOR` | `0.5` / `0.7` | A block (429, captcha, 403, Naukri 406) multiplies that board's rate on that phone by 0.5. A transport error or timeout multiplies it by 0.7 (every board on the phone if the caller named no board). |
| `PHONE_RATE_FLOOR_SHARE` | `0.10` | The adaptive rate never falls below 10% of the budget, so the phone keeps probing and can recover. Long rests after a block remain the proxy pool's per-board cooldown (`PROXY_BLOCKED_COOLDOWN_S`). |
| `PHONE_RATE_GROW_INTERVAL_S` / `PHONE_RATE_GROW_STEP_SHARE` | `600` / `0.10` | After 10 minutes with no cut, a successful request with healthy latency adds 10% of the budget; then it waits 10 minutes again. Floor to full budget takes about 90 minutes. Never above the budget. |
| `PHONE_RATE_HEALTHY_LATENCY_S` | `5.0` | The rate grows only while the phone's latency average is at or below this. |
| `PHONE_LATENCY_EWMA_ALPHA` | `0.3` | Weight of the newest successful request in the per-phone latency average (same as the proxy pool's selection average). |
| `PHONE_GAP_LATENCY_MAX_S` | `30` | The phone start gap is `max(JOBSPY_PROXY_PACE_SECONDS, latency average)`, capped at this. |
| `WELLFOUND_ROUTE` | `direct` (env/Vault) | `direct`: Wellfound runs on the server IP, one start per `WELLFOUND_START_GAP_S` (as before). `phone`: each unit takes a healthy phone from the proxy pool (`choose(site="wellfound")`), route key `phone:{label}:wellfound`; outcomes are reported to the pool like LinkedIn detail; it is charged only to that phone's `wellfound` budget (never LinkedIn or Naukri) and paced per phone at `WELLFOUND_START_GAP_S`. With no healthy phone the work waits and a `no_attempt` is recorded; it never falls back to the server IP. |
| `DISPATCH_PROCESSOR_CPU_CLOCK` | `thread` (env/Vault) | What the writer duty measures: `thread` = the writer's own CPU; `process` = the whole process (the old rule, which capped the feed at ~4.5k units/h). |
| `DISPATCH_PROCESSOR_CPU_DUTY` | `0.15` (env/Vault) | Maximum CPU duty of the single parse/write lane (was `0.10` on the process clock). |
| `DISPATCH_PROCESS_CPU_CEILING` | `0.5` (env/Vault) | Backstop: the writer pauses (max 2 s per unit) while the whole process used more CPU-seconds per second than this over `DISPATCH_PROCESS_CPU_WINDOW_S` (60 s). `0` = off. |
| `DISPATCH_HEALTH_COALESCE_S` | `30` (env/Vault) | Repeated identical source-health writes are deferred up to this long per source; failures and changes are written at once. `0` = every unit. |
| `DISPATCH_HANDOFF_PUT_TIMEOUT_S` | `0` (env/Vault) | How long the broker may block handing a result to a busy writer. `0` = never (was 0.1 s, which stalled starts 13-50% of the time under load). |
| `DISPATCH_LEVER_PAGED` | `1` (env/Vault) | Lever boards page through a restart-safe board-scan generation (one 250-row page per unit, streamed India filter), like SmartRecruiters. The code used to test `"le"` while Lever's code is `"lv"`, so every Lever board took the one-unit path that holds all pages in memory. `0` restores that path. |
| `DISPATCH_SELECTOR` | `wfq` (env/Vault) | Lane selection: `wfq` = weighted fair queueing (shares follow lane weights, 1 cost per unit); `deadline` = the old earliest-deadline rule (kill switch). |
| `DISPATCH_URGENT_EXPIRY_S` | `0` (env/Vault) | Optional: scan/board-page work expiring within this many seconds may win, at most every other pick. `0` = off (never exercised in the load lab). |
| `DISPATCH_MULTI_START_ATTEMPTS` | `0` (env/Vault) | Lane selections per broker pass after refusals. `0` = automatic (2 x lanes); `1` = the old one start per pass (kill switch). |
| `DISPATCH_IDLE_LANE_BACKOFF_S` | `1.0` (env/Vault) | Kill switch at `0`. A lane whose claim was empty is not claimed again for this long (was every pass: ~233 registry transactions/s while idle). New work on an idle lane starts at most this much later. |
| `DISPATCH_IDLE_SLEEP_S` | `0.05` | Broker sleep when no timer is pending (was `0.01`, but code clamped it to 0.05). |
| `DISPATCH_HOST_CPU_SAMPLE_S` | `15` | How often host busy/steal is sampled into `feed_host_cpu_ratio`. |
| `DISPATCH_FETCH_ERROR_BACKOFF` | `1` (env/Vault) | Kill switch. ON: a fetch that raises backs off that unit alone (scan pages and board pages use their durable retry with attempts and a dead state; plain boards push `next_poll_at` back 60 s doubling to 1 h; detail uses its freshness-bounded retry). The provider breaker is not charged. OFF: plain release, as before. A deploy stop (`dispatcher_stopping`) is always a plain release. |
| `DISPATCH_FETCH_ERROR_BOARD_BASE_S` / `_MAX_S` | `60` / `3600` | First and maximum backoff for a recurring board whose fetch raised. |
| `DISPATCH_FETCH_ERROR_ALERT_ATTEMPTS` | `8` | Consecutive exceptions on one board before it reports `dead` once (admin alert, rate-limited to one per provider+lane per 5 min). The board keeps retrying at the maximum backoff. |
| `PROVIDER_BREAKER_EVIDENCE_WINDOW_S` | `300` | Window used to aggregate distinct-target provider failures. |
| `JOBSPY_CATCHUP_MAX_HOURS` | `336` | Maximum lookback when an incomplete scan leaves a coverage watermark behind. |
| legacy `*_TICK_*`, `*_MAX_*_PER_TICK`, `*_FETCH_WORKERS` | source-specific | Manual/rollback compatibility only while the dispatcher is enabled. |

## 6. Listing queue and seen-URL cache

| Name | Value | Meaning |
|---|---|---|
| `LISTING_TIER_{HOT,FAST,MEDIUM,SLOW,FLOOR}_H` | `1 / 2 / 4 / 8 / 24` | Pace queues in hours. A target's tier is earned from whether it produces new rows, clamped to its own floor. `FLOOR` is a hard rule: every page is fetched at least daily. |
| `LISTING_SEED_WINDOW_S` | `1800` | Cold-start spread, so a freshly seeded queue does not all come due at once. |
| `LISTING_SEEN_TTL_DAYS` | `7` | Not longer than the 7-day job retention, so a weekly re-parse picks up edits and the cache cannot drift out of step. |
| `LISTING_MAX_RESOLVE_ATTEMPTS` | `3` | Failed second-step fetches before a row is retired. Without a cap, an unresolvable row crowds every new job out of the detail budget. |
| `NICHE_ZERO_NEW_ALERT_HOURS` | `6` | Hours of reading listing pages with nothing new before warning, once per episode. Measured in time, not pages: one dispatcher unit is one page, and deep pages of a scan are normally all seen. The seen-cache can only fail invisibly. |

## 7. Board registry polling

| Name | Value | Meaning |
|---|---|---|
| `POLL_{FAST,MEDIUM,SLOW,FLOOR}_H` | `3 / 6 / 12 / 24` | Hybrid Priority Scheduler pace queues, in hours. |
| `POLL_NEW_H` | `3` | Probation, before a board has been judged. |
| `POLL_DORMANT_H` | `20` | Maximum dormant observation interval. One-sided jitter can shorten it but never extend it beyond 20h. |
| `POLL_PROBATION_CHECKS` | `3` | Empty-India checks before a board goes dormant. |
| `POLL_MAX_BOARD_FAILURES` | `8` | Legacy compatibility value. Fetch failures no longer deactivate catalog members. |
| `REGISTRY_RECONCILE_H` | `6` | Fingerprint-gated sync of SQLite from the Mongo catalog. |
| `REGISTRY_SEED_SPREAD_H` | `48` | First poll of a bulk seed, spread over this window. |

## 8. Adapter tuning

| Name | Value | Meaning |
|---|---|---|
| `ATS_ENUM_CAP` / `WORKDAY_ENUM_CAP` | `2500` / `1500` | Slugs enumerated per host from Common Crawl during registry refresh. |
| `ATS_MAX_PAGES_PER_BOARD` | `30` | Several ATS APIs cap a response, so without an offset loop a big board is silently truncated. |
| `ATS_SR_COUNTRY` | `"in"` | SmartRecruiters server-side India scope: pages ~670 instead of ~5,700 on a big board. |
| `ATS_TL_LOCATION` | `"India"` | Taleo server-side scope: the NAME of a value in the zone's LOCATION facet. Its per-zone id is looked up; a zone with no such value is read whole and filtered by the location contract. `""` reads the whole section. |
| `ATS_IC_LOCATION` | `"India"` | iCIMS server-side scope: a country NAME for `searchLocation`. A country filter, measured 2026-10-03 (no Indianapolis rows). `""` reads the whole board. |
| `ATS_OC_LOCATION` | `"India"` | Oracle Recruiting Cloud server-side scope: a country NAME for the finder's `location`. Returned exactly the India rows on every tenant that has them (2026-10-02). `""` reads the whole board and lets the location contract filter it. |
| `ATS_DETAIL_UNITS_PER_TICK` | `80` | Maximum durable ATS detail debts drained per adapter tick; it limits requests, never matched jobs. |
| `WORKDAY_DETAIL_UNITS_PER_TICK` | `80` | Maximum durable Workday detail debts drained per adapter tick. |
| `ATS_SR_MAX_DETAIL_FETCHES` | `0` | Legacy compatibility only; SmartRecruiters now uses the shared ATS detail ledger. |
| `JOBSPY_HOURS_OLD` | `48` | JobSpy's own recency filter. |
| `NICHE_UNSTOP_MAX_PAGES` | `40` | Page-discovery rails. Not coverage settings — the tier policy keeps deep pages cheap; these only stop discovery growing without bound. |
| `NICHE_UNSTOP_PAGE_SIZE` | `100` | Code-owned A29 contract. Promoted after repeated live 30-vs-100 windows showed equal-or-better fresh unique recall with about two-thirds fewer requests; it is not an environment override. |
| `NICHE_INTERNSHALA_MAX_PAGES` | `100` | |
| `NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES` | `20` | |
| `NICHE_CUTSHORT_MAX_PAGES` | `80` | Safety rail for official Cutshort JSON pagination. |

## 9. Listing memory and archive

See [listing memory and archive](listing-memory-and-archive.md).

| Name | Value | Meaning |
|---|---|---|
| `LEDGER_GAP_DAYS` | `45` | A listing seen again within this gap is the same hiring cycle (a repost is dropped, a return is not new). After a longer gap it is a new cycle and is delivered as fresh. |
| `SOURCE_LISTING_TTL_DAYS` | `60` | A listing stored as a job is forgotten this long after it was last seen. Must stay above `LEDGER_GAP_DAYS` (45). Open listings are refreshed on every poll. Also carries the old `seen_jobs` clock. |
| `LISTING_UNPROCESSED_TTL_DAYS` | `7` | A listing never stored (foreign, stale, undated, unknown location; ~85% of rows) keeps a slim row this long after it was last seen. |
| `ARCHIVE_DEDUP_DAYS` | `14` | A content hash (source + company + title + location + experience + description) is remembered this long. While it is remembered, the same content is not stored again. |
| `ARCHIVE_FILE_HOURS` | `8` | One archive file per source per window of this many hours (UTC, from 00:00): three files per source per day. May be 1, 2, 3, 4, 6, 8, 12 or 24; another value is treated as 8. Rows wait on the server's disk for up to one window. |
| `ARCHIVE_RETRY_MAX_MB` | `8` | Rows whose spool write failed (full disk, I/O error) wait in memory up to this size; above it the oldest are dropped and counted. |
| `ARCHIVE_UPLOAD_ALERT_HOURS` | `6` | After this many hours of failed uploads the admins are alerted (and again at the same interval). |
| `ARCHIVE_MAX_LOCAL_MB` | `2048` | If uploads keep failing, the oldest finished spool files are deleted above this size. |
| `ARCHIVE_PREFIX` | `archive/v2` | Object name prefix: `<prefix>/dt=<date>/hour=<hour>/<source>.jsonl.gz`. Version 2 = one record per fetched item, as the source sent it. |
| `LISTING_BACKUP_PREFIX` | `backups/listing-memory` | Object name prefix for the daily SQLite backup. |
| `OCI_BUCKET_NAME` | `pigeon-feed-bucket` | Object Storage bucket for the archive and the backup. Not a secret: access comes from the bucket policy. |
| `OCI_OBJECT_NAMESPACE` | `axbixnx1thd9` | Tenancy namespace (GetNamespace is used only if this is empty). |

## 10. Reliability and capacity

| Name | Value | Meaning |
|---|---|---|
| `CIRCUIT_FAIL_THRESHOLD` | `3` | Consecutive failing runs before a source's breaker opens. |
| `CIRCUIT_COOLDOWN_MINUTES` | `60` | How long the breaker stays open. |
| `CAPACITY_LIMIT_MB` | `512` | Atlas M0 free tier. |
| `CAPACITY_ALERT_JOBS_PER_DAY` | `30000` | Alert fires on a projection, not today's disk: every job has a 2-day TTL, so steady state is retention × daily ingest. At ~4.7 KB/job (uncompressed data + index, which is what M0 bills) the limit is ~41k/day; 30k leaves ~25% headroom. The check reads `dataSize`, not the compressed `storageSize`. |
| `CAPACITY_ALERT_PROJECTED_PCT` | `75` | Projected-usage threshold that triggers the alert. |
| `CAPACITY_CHECK_H` | `24` | Once a day is plenty. |

Maintenance intervals are persisted in SQLite rather than counted from process start. The fixed
`registry_snapshot` is due every five minutes and the bounded terminal-work purge every six hours;
local catalog reconciliation is due every six hours; remote Cutshort and Wellfound catalogs
refresh weekly; janitor and listing-cache prune are due daily. `REGISTRY_RECONCILE_H` and
`CAPACITY_CHECK_H` supply the two configurable durable intervals above. One 30-second
`maintenance_lane` only pumps due work and never owns the schedule, so a deploy cannot reset or
repeat these clocks. See
[durable-maintenance-and-provider-observability](./durable-maintenance-and-provider-observability.md).
