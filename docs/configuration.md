# Configuration reference

All runtime configuration lives in [`src/config.py`](../src/config.py) as the `Config`
class. Values are read from environment variables (loaded from `.env` in dev, from OCI
Vault in prod — see [secrets](#secrets--environment)). Two helpers, `_int_env` and
`_float_env`, treat a **set-but-empty** var (`FOO=`) as the default rather than crashing —
so a blank line in Vault or `.env` never takes the process down.

**The single most important rule: every ingestion and delivery capability is gated OFF by
default.** A fresh boot fetches nothing and delivers nothing until you flip the specific
flags. This is the top guardrail (see [AGENTS.md](../AGENTS.md)).

---

## Global mode

| Var | Default | Meaning |
|---|---|---|
| `DEVELOPMENT_MODE` | unset (prod) | `1` selects the `*_DEV` credential variants (`MONGO_URI_DEV`, `BOT_SERVICE_URL_DEV`, `WORKER_API_KEY_DEV`, `GROQ_API_KEY_DEV`, `TELEGRAM_*_DEV`, …) and **skips the OCI Vault load**. |
| `OCI_SECRET_ID` | unset | OCID of the Vault secret bundle the prod box self-hydrates from at boot (`load_oci_secrets`). Empty/blank → skip. See [ci-cd-and-deploy](./ci-cd-and-deploy.md). |
| `LOG_LEVEL` | `INFO` | Set `DEBUG` to emit the per-item debug logs (normally suppressed — see [observability](./observability.md)). |
| `METRICS_PORT` | `9109` | Port for the in-process Prometheus `/metrics` pull server. |

## Source master switches

Each structured source has an `*_ENABLED` flag (run its scheduled job at all) and a
`*_DELIVER` flag (mark its ingested jobs as deliverable). **Both default OFF.** A source can
run ingest-only (`*_ENABLED=1`, `*_DELIVER=0`) to build the corpus without pushing to users.

| Source | Enable | Deliver | Notes |
|---|---|---|---|
| ATS (Greenhouse/Lever/Ashby/SmartRecruiters/Workable/Breezy) | `ATS_INGESTER_ENABLED` | `ATS_DELIVER` | Registry-backed; 30-min tick, real cadence from the poll scheduler. |
| Workday | `WORKDAY_ENABLED` | `WORKDAY_DELIVER` | Registry-backed; 30-min tick. |
| JobSpy (Indeed/Naukri/LinkedIn) | `JOBSPY_ENABLED` | `JOBSPY_DELIVER` | `JOBSPY_PROXIES` (comma-separated `user:pass@host:port`) required to unlock Naukri/LinkedIn. |
| Niche (Unstop/Cutshort/Internshala) | `NICHE_ENABLED` | `NICHE_DELIVER` | 2h tick; walks each listing to exhaustion (~4 min/run). See [niche-adapter](./niche-adapter.md). |
| Naukri (headed browser) | `NAUKRI_ENABLED` | `NAUKRI_DELIVER` | `NAUKRI_HEADLESS` default `0` (headless is Access-Denied); needs xvfb on server. |
| Wellfound (headed browser) | `WELLFOUND_ENABLED` | `WELLFOUND_DELIVER` | DataDome; needs xvfb. |
| RSS / Google-Alerts | `RSS_ENABLED` (default **`1`**) | n/a | The one source ON by default. Set `0` for a structured-only run. |

## Delivery

| Var | Default | Meaning |
|---|---|---|
| `DELIVERY_ENABLED` | `0` | Global kill switch for the delivery worker (the single pusher). |
| `MAX_DELIVER_AGE_HOURS` | `24` | Freshness gate: only jobs published within this window are ever pushed. Older jobs are still stored (corpus/dedup) but never notified — so a deep backfill can't spam users. |
| `DELIVERY_MAX_PER_RUN` | `200` | Batch cap per delivery tick. |
| `DELIVERY_PACE_SECONDS` | `0.2` | Sleep between posts (paces the bot). |
| `BOT_SERVICE_URL` / `BOT_SERVICE_URL_DEV` | unset | Base URL the worker POSTs to (`/api/v1/job-alert`). |
| `WORKER_API_KEY` / `WORKER_API_KEY_DEV` | unset | Shared bearer token; must equal the bot's value. |

## Fetch shaping

| Var | Default | Meaning |
|---|---|---|
| `FRESH_MODE` | `1` | Shallow newest-pages fetch (cheap hourly cycles). `0` = deep one-off backfill (more pages, larger `results_per_query`). **Does not apply to niche** — its listings aren't recency-ordered, so a shallow read sees nothing new; there it only zeroes the Cutshort date budget. |
| `JOBSPY_HOURS_OLD` | `48` | JobSpy's native recency filter (only jobs newer than this). |
| `ATS_ENUM_CAP` | `2500` | Per-host slug enumeration cap during ATS registry refresh. |
| `WORKDAY_ENUM_CAP` | `1500` | Same for Workday. |
| `NICHE_UNSTOP_MAX_PAGES` | `40` | Safety rail on the Unstop walk. It reports `last_page` (34 / 26) and stops there, so this is never normally reached. |
| `NICHE_INTERNSHALA_MAX_PAGES` | `100` | What actually bounds the Internshala `/jobs/` walk (no page count is published). 5 of 6 categories end by page 15; `it-jobs` runs past 120 but its far tail is stale. Hitting it logs `niche_truncated` (INFO — expected for `it-jobs`). |
| `NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES` | `6` | Depth for the Internshala `/internships/` tree — a separate, much fresher corpus (52–76% posted within 24h vs 10–12% for `/jobs/`). Unlike `/jobs/` it *is* recency-ordered, so this is a coverage setting rather than a safety rail: page 5 is already ~a week old. Set either page cap to `0` to skip that tree. |
| `NICHE_CUTSHORT_DETAIL_BUDGET` | `80` | Per-run budget for the Cutshort per-job detail GET that resolves `datePosted`. The listing has no date at all, so without this Cutshort is 100% undeliverable. Window rotates per run so successive runs sweep the corpus. |
| `CATEGORY_LLM` | `0` | Optional Groq fallback to categorize titles the rules can't place. Off by default to spare shared Groq quota; cached. |

## Board registry & scheduler

See [registry-and-scheduler](./registry-and-scheduler.md) for the full model.

| Var | Default | Meaning |
|---|---|---|
| `REGISTRY_DB_PATH` | `data/registry.db` | Local SQLite polling engine. **Must live on a Docker volume in prod** or a redeploy wipes it. |
| `ATS_MAX_BOARDS_PER_RUN` | `800` | Per-run due-board cap (bounds wall-clock + memory). |
| `WORKDAY_MAX_BOARDS_PER_RUN` | `800` | Same for Workday. |
| `ATS_FETCH_WORKERS` | `32` | Thread pool for per-board fetch (I/O-bound). |
| `WORKDAY_FETCH_WORKERS` | `24` | Same for Workday. |
| `ATS_MAX_PAGES_PER_BOARD` | `30` | Per-board posting pagination cap. SmartRecruiters pages 100/response and Zappyhire 50; without an offset loop a big board is silently truncated. Hitting the cap logs a `status=truncated` warning — it is never silent. |
| `ATS_SR_COUNTRY` | `in` | SmartRecruiters server-side geo scope (`&country=in`), so a big board pages ~670 postings instead of ~5,700. Set to `""` to fetch unscoped and let `is_india()` filter client-side (complete, incl. global-remote, but far more requests). |
| `ATS_SR_MAX_DETAIL_FETCHES` | `40` | Per-board budget for the SmartRecruiters per-posting JD detail GET (the N+1, serial + 0.2–0.6 s jitter). Pagination raised India yield per board from ~3 to ~170, so this stops one board dominating a run. Over-budget postings keep their structured `experienceLevel`, just no JD fallback. |
| `POLL_FAST_H` | `3` | HPS 4–5 queue cadence (hours). |
| `POLL_MEDIUM_H` | `6` | HPS 3 queue. |
| `POLL_SLOW_H` | `12` | HPS 2 queue. |
| `POLL_FLOOR_H` | `24` | HPS 1 floor queue. |
| `POLL_NEW_H` | `3` | Probation ("new") board cadence. |
| `POLL_DORMANT_H` | `168` (7d) | Dormant (alive but dead-for-India) re-check cadence. |
| `POLL_PROBATION_CHECKS` | `3` | Empty-India checks before a probation board goes dormant. |
| `POLL_MAX_BOARD_FAILURES` | `8` | Consecutive fetch errors → deactivate the board. |
| `REGISTRY_RECONCILE_H` | `6` | How often the SQLite engine reconciles from the Mongo catalog. |
| `REGISTRY_SEED_SPREAD_H` | `48` | Window over which a bulk catalog add is spread so it doesn't all come due at once. |

## Dedup / repost ledger

| Var | Default | Meaning |
|---|---|---|
| `LEDGER_GAP_DAYS` | `21` | A `dedup_key` seen again within this window = continuous repost → dropped. Seen again after a longer gap = new hiring cycle → re-delivered fresh. |
| `SEEN_TTL_DAYS` | `60` | `seen_jobs` ledger TTL: forget a key not seen for this long (its next appearance counts as new). |

## Circuit breaker

| Var | Default | Meaning |
|---|---|---|
| `CIRCUIT_FAIL_THRESHOLD` | `3` | Consecutive failing runs before a source's breaker opens. |
| `CIRCUIT_COOLDOWN_MINUTES` | `60` | How long the breaker stays open (source is skipped). |
| `SOURCE_MISFIRE_GRACE_CYCLES` | `1.0` | How late a source run may start and still run, as a multiple of its own cadence. APScheduler's default is **1 second**, which silently drops a run whenever the 3-worker blocking pool is busy. Harmless for the registry-backed sources (their tick is just a "who is due?" pump), but for the registry-less ones the tick *is* the fetch, so a dropped tick loses the whole window. `coalesce=True` collapses a backlog into one run. |

## Secrets & environment

Credentials are **never** committed. In dev they come from `.env` (git-ignored); in prod the
box self-hydrates from OCI Vault at boot via `load_oci_secrets()`:

- If `DEVELOPMENT_MODE=1` → skip Vault entirely, use local env.
- Else read `OCI_SECRET_ID`, fetch the bundle with an **Instance Principal signer** (no keys
  on disk), base64-decode, parse as JSON **or** `KEY=VALUE` `.env` format, and inject each
  key into `os.environ`.
- On any failure it logs and **falls back to local env** (fail-open) rather than crashing.

Required by `Config.validate()` at startup: `GROQ_API_KEYS`, `MONGO_URI`,
`TELEGRAM_CHAT_ID`, `TELEGRAM_BOT_TOKEN`. Missing any of these aborts the boot.

> Related: [ci-cd-and-deploy](./ci-cd-and-deploy.md) explains how `OCI_SECRET_ID` +
> `DEVELOPMENT_MODE=0` are injected through the SSH deploy step.
