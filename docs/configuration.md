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
[source-pacing-and-server-split](./source-pacing-and-server-split.md).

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
| `METRICS_PORT` | `9109` | Prometheus `/metrics` port that Alloy scrapes. |

## Source switches

Each source has `*_ENABLED` (run its scheduled job at all) and `*_DELIVER` (mark its ingested
jobs as deliverable). **Both default OFF.** A source can run ingest-only (`*_ENABLED=1`,
`*_DELIVER=0`) to build the corpus without pushing to users.

| Source | Enable | Deliver | Notes |
|---|---|---|---|
| ATS (Greenhouse/Lever/Ashby/SmartRecruiters/Workable/Breezy/…) | `ATS_INGESTER_ENABLED` | `ATS_DELIVER` | Registry-backed; 2-min tick draining a bounded batch. |
| Workday | `WORKDAY_ENABLED` | `WORKDAY_DELIVER` | Registry-backed; 10-min tick. |
| Oracle Recruiting Cloud | `ORACLE_ENABLED` | `ORACLE_DELIVER` | Registry-backed; 10-min tick. Its own kind because a board is a (host, site) pair, not a slug. Added 2026-08-29. |
| Niche (Unstop/Cutshort/Internshala) | `NICHE_ENABLED` | `NICHE_DELIVER` | Queue-backed; 2-min tick. See [niche-adapter](./niche-adapter.md). |
| JobSpy (Indeed/LinkedIn/Naukri) | `JOBSPY_ENABLED` | `JOBSPY_DELIVER` | One switch, three sites. **LinkedIn and Naukri both use our own clients**, not the library — see [linkedin-adapter](./linkedin-adapter.md) and [sources-and-adapters](./sources-and-adapters.md). Only Indeed still calls jobspy. A proxy is required for LinkedIn/Naukri unless `JOBSPY_ALLOW_DIRECT=1`. |
| Wellfound (headed browser) | `WELLFOUND_ENABLED` | `WELLFOUND_DELIVER` | DataDome; needs xvfb. Intended for the second server. |
| RSS / Google-Alerts | `RSS_ENABLED` (default **`1`**) | n/a | The one source ON by default. |

Other switches:

| Var | Default | Meaning |
|---|---|---|
| `DELIVERY_ENABLED` | `0` | Global kill switch for the delivery worker, the single component that pushes to the bot. On a multi-server split, exactly one server sets this. |
| `FRESH_MODE` | `1` | Scheduled runs fetch shallow. Set `0` for a one-off deep backfill. |
| `CATEGORY_LLM` | `0` | Groq fallback for titles the category rules cannot place. Off to spare shared quota. |
| `CAPACITY_ALERT_ENABLED` | `1` | Atlas storage projection alert (admin-only). |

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

Every source is a **small tick** draining a **bounded batch**. Throughput is tick × batch; the
batch also caps peak load, memory and wall-clock. **Raise the batch as a catalog grows, never
the tick** — a longer tick collects everything that came due in that window and fires it at
once, which is what produced the periodic CPU spikes.

| Name | Value | Capacity/day |
|---|---|---|
| `ATS_TICK_MINUTES` / `ATS_MAX_BOARDS_PER_RUN` / `ATS_FETCH_WORKERS` | `2.0` / `80` / `8` | 57,600 board-fetches against ~37,900 boards |
| `WORKDAY_TICK_MINUTES` / `WORKDAY_MAX_BOARDS_PER_RUN` / `WORKDAY_FETCH_WORKERS` | `10.0` / `8` / `4` | 1,152 against ~76 boards |
| `ORACLE_TICK_MINUTES` / `ORACLE_MAX_BOARDS_PER_RUN` / `ORACLE_FETCH_WORKERS` | `10.0` / `8` / `4` | 1,152 board-fetches. Sized like Workday: the same small population of large enterprises. 200 rows per request means a board is usually ONE request. |
| `NICHE_TICK_MINUTES` / `NICHE_MAX_TARGETS_PER_TICK` | `2.0` / `8` | 5,760 listing pages |
| `NICHE_CUTSHORT_DETAIL_PER_TICK` | `3` | Cutshort's date lives on each job's own page. |
| `JOBSPY_TICK_MINUTES` | `60.0` | Not queue-backed yet, so still whole-run. |
| `SOURCE_MISFIRE_GRACE_CYCLES` | `1.0` | How late a tick may start and still run, as a multiple of its interval. APScheduler's default is 1 second, which drops any run that cannot start instantly. |

## 6. Listing queue and seen-URL cache

| Name | Value | Meaning |
|---|---|---|
| `LISTING_TIER_{HOT,FAST,MEDIUM,SLOW,FLOOR}_H` | `1 / 2 / 4 / 8 / 24` | Pace queues in hours. A target's tier is earned from whether it produces new rows, clamped to its own floor. `FLOOR` is a hard rule: every page is fetched at least daily. |
| `LISTING_SEED_WINDOW_S` | `1800` | Cold-start spread, so a freshly seeded queue does not all come due at once. |
| `LISTING_SEEN_TTL_DAYS` | `7` | Deliberately shorter than the 10-day job retention, so a weekly re-parse picks up edits and the cache cannot drift out of step. |
| `LISTING_MAX_RESOLVE_ATTEMPTS` | `3` | Failed second-step fetches before a row is retired. Without a cap, an unresolvable row crowds every new job out of the detail budget. |
| `NICHE_ZERO_NEW_ALERT_TICKS` | `120` | Consecutive ticks reading listings but finding nothing new before warning (~4h). The seen-cache can only fail invisibly. |

## 7. Board registry polling

| Name | Value | Meaning |
|---|---|---|
| `POLL_{FAST,MEDIUM,SLOW,FLOOR}_H` | `3 / 6 / 12 / 24` | Hybrid Priority Scheduler pace queues, in hours. |
| `POLL_NEW_H` | `3` | Probation, before a board has been judged. |
| `POLL_DORMANT_H` | `168` | 7d: alive but never yields India jobs. |
| `POLL_PROBATION_CHECKS` | `3` | Empty-India checks before a board goes dormant. |
| `POLL_MAX_BOARD_FAILURES` | `8` | Consecutive errors before a board is deactivated. |
| `REGISTRY_RECONCILE_H` | `6` | Fingerprint-gated sync of SQLite from the Mongo catalog. |
| `REGISTRY_SEED_SPREAD_H` | `48` | First poll of a bulk seed, spread over this window. |

## 8. Adapter tuning

| Name | Value | Meaning |
|---|---|---|
| `ATS_ENUM_CAP` / `WORKDAY_ENUM_CAP` | `2500` / `1500` | Slugs enumerated per host from Common Crawl during registry refresh. |
| `ATS_MAX_PAGES_PER_BOARD` | `30` | Several ATS APIs cap a response, so without an offset loop a big board is silently truncated. |
| `ATS_SR_COUNTRY` | `"in"` | SmartRecruiters server-side India scope: pages ~670 instead of ~5,700 on a big board. |
| `ATS_SR_MAX_DETAIL_FETCHES` | `40` | Caps the SmartRecruiters per-posting JD fetch (an N+1). |
| `ATS_TRAKSTAR_PAGE_SIZE` | `100` | Trakstar renders 25 openings with **no pagination control**, so a single GET silently truncates a bigger board (one live tenant: 25 of 43). The undocumented `limit`/`p` params both work. |
| `ATS_ICIMS_MAX_DETAIL_FETCHES` | `40` | iCIMS keeps the POSTING DATE on the job page, so unlike SmartRecruiters' budget this one decides whether a row is deliverable at all. Over-budget rows are kept with `published=None` and the fetcher logs `budget_exhausted`. |
| `ATS_SF_MAX_PAGES` | `6` | SuccessFactors listing depth — deliberately **not** the shared 30-page cap. Its listing is recency-ordered, so depth buys backfill not freshness, and each row costs a paced detail GET. Page size is per-tenant (SAP 25, Bayer 10) and is learned from page 1, never assumed. |
| `ATS_SF_MAX_DETAIL_FETCHES` | `60` | Same story for SuccessFactors, and sized higher because its listing is India-scoped server-side so almost every row is worth the GET. |
| `ATS_SF_LOCATION` | `"India"` | SuccessFactors server-side location facet. Verified to be a real facet, not a substring match — `locationsearch=Indiana` returns 0 rows on a site whose India feed is full. `""` fetches unscoped. |
| `ORACLE_PAGES_PER_BOARD` | `3` | 200 rows a page, so 600 postings — well past the India-scoped total of every tenant measured (largest: 181). |
| `ORACLE_SCOPE_LOCATION` | `"India"` | The location **name** each ORC tenant is asked to scope to. The facet **id is per-tenant**, so it is resolved from that tenant's own facet tree and cached per process — never hardcoded. (It was, briefly: Oracle's id returned 0 rows on 7 of 8 live tenants, and a 0-row board reads as healthy-but-empty, so the platform would have gone dormant silently.) A tenant with no matching facet falls back to an unscoped fetch filtered by `is_india` — more requests, same jobs. `""` disables scoping. **Do not substitute `keyword=India`** — that is full-text and returns Singapore and Nashville. |
| `ORACLE_MAX_DETAIL_FETCHES` | `40` | Caps the per-requisition detail GET. Oracle's listing already carries the date, so this is a quality budget, not a deliverability one. |
| `JOBSPY_HOURS_OLD` | `48` | JobSpy's own recency filter. |
| `NICHE_UNSTOP_MAX_PAGES` | `40` | Page-discovery rails. Not coverage settings — the tier policy keeps deep pages cheap; these only stop discovery growing without bound. |
| `NICHE_INTERNSHALA_MAX_PAGES` | `100` | |
| `NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES` | `20` | |

## 9. Dedup ledger

| Name | Value | Meaning |
|---|---|---|
| `LEDGER_GAP_DAYS` | `21` | A key seen again within this gap is a continuous repost and is dropped. Seen after a longer gap, it is a new hiring cycle and is delivered as fresh. |
| `SEEN_TTL_DAYS` | `60` | Forget a key not seen for this long. |

## 10. Reliability and capacity

| Name | Value | Meaning |
|---|---|---|
| `CIRCUIT_FAIL_THRESHOLD` | `3` | Consecutive failing runs before a source's breaker opens. |
| `CIRCUIT_COOLDOWN_MINUTES` | `60` | How long the breaker stays open. |
| `CAPACITY_LIMIT_MB` | `512` | Atlas M0 free tier. |
| `CAPACITY_ALERT_JOBS_PER_DAY` | `15000` | Alert fires on a projection, not today's disk: every job has a 10-day TTL, so steady state is retention × daily ingest. ~2.6 KB/job on disk gives ~19.7k/day at the limit; 15k leaves ~25% headroom. |
| `CAPACITY_ALERT_PROJECTED_PCT` | `75` | Projected-usage threshold that triggers the alert. |
| `CAPACITY_CHECK_H` | `24` | Once a day is plenty. |
