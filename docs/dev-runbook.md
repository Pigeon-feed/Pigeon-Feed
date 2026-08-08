# Dev runbook

How to run the feed locally end-to-end and watch a job travel fetch → process → push to a **dev**
Telegram bot. Dev creds only; nothing touches prod.

---

## Prerequisites

- **`feed/.venv`** (Python 3.12). No xvfb/browser needed for ATS/Workday/JobSpy (all plain
  HTTP) — only Wellfound still needs a headed browser. Naukri stopped needing one 2026-08-08.
- **Dev Mongo** — connected via `DEVELOPMENT_MODE=1` (uses your `*_DEV` creds, skips OCI Vault).
  It already holds the seeded `ats_boards` catalog.
- **A dev Telegram bot** you've subscribed to, with onboarding finished (`preferences_set=True`)
  and a category the ATS jobs will match (e.g. *Software Engineering and Development*).
- The feed's `WORKER_API_KEY` must equal the bot's `WORKER_API_KEY_DEV`, and `BOT_SERVICE_URL`
  must point at the dev bot (default `http://localhost:8000`).

The two processes are connected by `BOT_SERVICE_URL` (feed → bot) + the shared key:

```
FEED (main.py or the one-shot)
  ATS/Workday adapter --reads DUE boards--> local SQLite registry (data/registry.db)
             --fetches--> real ATS APIs --RawJobs--> pipeline.ingest --> jobs (DEV Mongo)
  delivery worker --polls processed+fresh--> POST /api/v1/job-alert (Bearer WORKER_API_KEY)
                                                     |
BOT (bot/main.py, dev port 8000) <-------------------+
  FastAPI receives the alert --> broadcaster matches your dev user --> sends to Telegram
```

---

## Env (ATS-only example)

```
DEVELOPMENT_MODE=1        # dev Mongo, skip OCI Vault
RSS_ENABLED=0            # structured-only: no RSS discoverer / enrichment loop
ATS_INGESTER_ENABLED=1   # run the ATS adapter (also triggers the registry bootstrap)
ATS_DELIVER=1            # mark ATS jobs deliverable
DELIVERY_ENABLED=1       # the delivery worker pushes to the bot
BOT_SERVICE_URL=http://localhost:8000
WORKER_API_KEY=<same value as the bot's WORKER_API_KEY_DEV>
# leave JOBSPY/NICHE/WORKDAY/WELLFOUND *_ENABLED unset (=0)
```

Set `DELIVERY_ENABLED=0` to test ingest only (no bot needed — jobs just land in `jobs`).

---

## Registry bootstrap

On first run the feed auto-bootstraps `data/registry.db` from the dev catalog (no-op once
populated — it never clobbers live poll state). Useful commands:

- Rebuild fresh: `rm -f data/registry.db*`.
- Inspect tiers:
  `sqlite3 data/registry.db "SELECT poll_tier, COUNT(*) FROM ats_boards GROUP BY poll_tier"`.
- Inspect state:
  `sqlite3 data/registry.db "SELECT id,last_status,india_count,poll_tier FROM ats_boards WHERE last_status IS NOT NULL LIMIT 20"`.

---

## Running

### Option A — one-shot (recommended for a first look)

[`tests/manual_tests/dev_run_once.py`](../tests/manual_tests/dev_run_once.py) skips the 30-min
scheduler wait: it bootstraps the registry, **forces N India boards due now** (across Greenhouse/
Lever/Workable/Ashby/SmartRecruiters, and Workday if seeded), clears their ETags (so a prior
session's 304 cache doesn't return empty), runs the ATS **and Workday** sources once, embeds, then
delivers immediately.

```
DEVELOPMENT_MODE=1 ATS_INGESTER_ENABLED=1 WORKDAY_ENABLED=1 DELIVERY_ENABLED=1 \
ATS_DELIVER=1 WORKDAY_DELIVER=1 BOT_SERVICE_URL=http://localhost:8000 \
WORKER_API_KEY=<dev key> \
./.venv/Scripts/python.exe tests/manual_tests/dev_run_once.py 25
```

`25` = India boards per source this run (raise for a bigger batch). The script defaults its
delivery **freshness window to 720h (30 days)** so you actually see deliveries (most ATS jobs are
older than the 24h prod window). Change `DEV_FRESHNESS_HOURS` at the top of the script — it sets
`Config.MAX_DELIVER_AGE_HOURS` directly, because tuning values are constants now, not env vars.

> The script's docstring still calls itself `dev_ats_once.py` (a stale name) and describes it as
> ATS-only — the actual file is `dev_run_once.py` and it runs **both** ATS and Workday. Trust the
> code.

### Option B — the real worker

`./.venv/Scripts/python.exe main.py` with the env above. Structured sources fire on their
interval (ATS every 2 min and Workday every 10 min, each draining a bounded batch and gated
further by every board's `next_poll_at`) and delivery every 15 min — good for watching
steady-state, slow for a first look.

---

## Dev vs prod freshness gate

| | Prod | Dev one-shot |
|---|---|---|
| `Config.MAX_DELIVER_AGE_HOURS` | **24h** | **720h** (30 days, set by the script) |

The freshness gate is why you may see "ingested N, delivered few": delivery only pushes jobs
published within the window. Many ATS jobs are older than 24h → skipped in prod; the 720h dev
default surfaces them so you can watch delivery.

---

## What to watch

Canonical log events (filter by `run_id`):

- **`source_run_complete`** — fetched, per_platform, unique, duplicates, per_category,
  per_experience, fetch_ms, pipeline_ms.
- **`pipeline_ingest_complete`** — candidates / written / deduped / reposts / dropped_nontech /
  dropped_scam.
- **`delivery_run_complete`** — considered / delivered / failed.
- **Metrics** — `http://127.0.0.1:9109/metrics` (only when running `main.py`).

---

## Gotchas ("ingested N, delivered few")

1. **Freshness gate** (above) — the most common cause.
2. **Category match** — your dev user needs a preferred category matching the jobs (mostly
   *software engineering and development*) and `preferences_set=True`.
3. **Bot must be up** for delivery to land (else `delivery_post_failed` in the feed logs). For
   ingest-only, set `DELIVERY_ENABLED=0`.
4. **Per-user anti-spam** (bot side) — hourly cap + daily budget + fingerprint dedup means a
   re-run won't re-send the same job; use a fresh dev user or clear the bot's per-user dedup.
5. **ETag/304 cache** — a re-fetch of an unchanged board returns empty (correct prod behavior);
   the one-shot clears ETags so dev re-runs get fresh data.

---

## Cleanup

`data/registry.db*` is git-ignored and throwaway — delete to rebuild. The one-shot script is a
dev helper, not part of the app.
