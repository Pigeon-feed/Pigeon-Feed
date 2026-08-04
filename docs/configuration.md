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
| Niche (Unstop/Cutshort/Internshala) | `NICHE_ENABLED` | `NICHE_DELIVER` | Queue-backed like ATS/Workday: a 2-min tick drains a few listing pages from SQLite, so the load is a flat trickle rather than a burst. See [niche-adapter](./niche-adapter.md). |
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
| `FRESH_MODE` | `1` | Shallow newest-pages fetch (cheap hourly cycles). `0` = deep one-off backfill (more pages, larger `results_per_query`). **Does not apply to niche** — its coverage is governed by the listing queue's pace tiers, not by a per-run depth. |
| `JOBSPY_HOURS_OLD` | `48` | JobSpy's native recency filter (only jobs newer than this). |
| `ATS_ENUM_CAP` | `2500` | Per-host slug enumeration cap during ATS registry refresh. |
| `WORKDAY_ENUM_CAP` | `1500` | Same for Workday. |
| `NICHE_UNSTOP_MAX_PAGES` | `40` | Rail on how deep page-DISCOVERY may grow the Unstop queue. The API reports `last_page` (37 / 27 observed) and discovery stops there, so this is never normally reached. |
| `NICHE_INTERNSHALA_MAX_PAGES` | `100` | Rail on page-discovery for the Internshala `/jobs/` tree (no page count is published). Five of six categories end by page ~12; `it-jobs` runs past 160, so this is what bounds it. |
| `NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES` | `20` | Discovery rail for the Internshala `/internships/` tree — a separate, much fresher corpus (52–76% posted within 24h vs 10–12% for `/jobs/`). It *is* recency-ordered, so its deep pages earn the 24h floor on their own; the rail only has to sit above the tree's real end (~page 16) for discovery to find it. |
| `NICHE_TICK_MINUTES` | `2` | How often the niche adapter drains its listing queue. Minutes, not hours: a 1h pace queue can only be honoured if the pump runs far more often than the queue it drains. |
| `NICHE_MAX_TARGETS_PER_TICK` | `8` | Targets (listing pages) fetched per tick. This is what bounds a tick's wall-clock, memory and request rate — the knob that keeps the load flat instead of bursty. 8 × 720 ticks = 5,760 fetches/day of capacity against a ~4,000/day steady state. |
| `NICHE_CUTSHORT_DETAIL_PER_TICK` | `3` | Per-tick budget for the Cutshort detail GET that resolves `datePosted`. The listing has no date at all, so without it Cutshort is 100% undeliverable. Unlike the old rotating window, it is spent ONLY on listings whose date we do not yet have. |
| `NICHE_ZERO_NEW_ALERT_TICKS` | `120` | Consecutive ticks that read listings but find nothing new before warning (`listing_starvation_suspected`). The seen-cache's only invisible failure mode: fetches succeed, nothing errors, and the feed silently stops producing. ~4h at the default tick. |
| `LISTING_TIER_{HOT,FAST,MEDIUM,SLOW,FLOOR}_H` | `1/2/4/8/24` | Pace queues for listing targets. A target's tier is earned from whether it produces new rows, clamped to its own floor. `FLOOR` is a hard rule: every page is fetched at least daily. |
| `LISTING_SEEN_TTL_DAYS` | `7` | How long a processed job URL stays cached. Deliberately shorter than the 10-day Mongo retention, so a weekly re-parse is a no-op upsert that picks up edits and stops the cache drifting out of step with the collection. |
| `LISTING_SEED_WINDOW_S` | `1800` | Cold-start spread for a freshly seeded queue, so first polls trickle rather than stampede. |
| `CATEGORY_LLM` | `0` | Optional Groq fallback to categorize titles the rules can't place. Off by default to spare shared Groq quota; cached. |

## Board registry & scheduler

See [registry-and-scheduler](./registry-and-scheduler.md) for the full model.

| Var | Default | Meaning |
|---|---|---|
| `REGISTRY_DB_PATH` | `data/registry.db` | Local SQLite polling engine. **Must live on a Docker volume in prod** or a redeploy wipes it. |
| `ATS_TICK_MINUTES` | `2` | How often the ATS tick runs. Minutes, not hours: the registry spreads *which* board is due, but a long tick collects everything due in that whole window and fires it at once, which throws the spreading away. |
| `ATS_MAX_BOARDS_PER_RUN` | `80` | Boards per tick. This is the real capacity knob: 80 x 720 ticks = 57,600 board-fetches/day against 37,863 boards, so the 24h floor has 1.5x headroom. **Raise this, not the tick, as the catalog grows** - a longer tick brings the burst back. |
| `WORKDAY_TICK_MINUTES` | `10` | Workday is 76 boards, not 37k. A longer tick is fine *because* the batch is small; the burst is batch x concurrency, not the interval. |
| `WORKDAY_MAX_BOARDS_PER_RUN` | `8` | Boards per tick. 1,152/day against 76 boards. |
| `ATS_FETCH_WORKERS` | `8` | Thread pool for per-board fetch (I/O-bound). |
| `WORKDAY_FETCH_WORKERS` | `4` | Same for Workday. Peak concurrent requests across both sources is now ~12, down from 56. |
| `JOBSPY_TICK_MINUTES` | `60` | JobSpy is not queue-backed yet, so it still runs whole-run. Drops to minutes once its queries become queue targets. |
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
