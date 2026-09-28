# Dev runbook

How to run the feed locally end-to-end and watch a job travel fetch → process → push to a **dev**
Telegram bot. Dev creds only; nothing touches prod.

---

## Prerequisites

- **`feed/.venv`** (Python 3.12). No xvfb/browser is needed for ATS, Workday, JobSpy, niche,
  or Wellfound. Wellfound now reads structured Apollo state with `curl_cffi`; Naukri stopped
  needing a browser on 2026-08-08.
- **Dev Mongo** — connected via `DEVELOPMENT_MODE=1` (uses your `*_DEV` creds, skips OCI Vault).
  It already holds the seeded `ats_boards` catalog.
- **A dev Telegram bot** you've subscribed to, with onboarding finished and at least one current,
  versioned, calibrated role profile (for example *Backend Engineer*). Merely having an old
  `ideal_role` is not enough after the matching-readiness contract changed.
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

[`tests/manual_tests/dev_run_once.py`](../tests/manual_tests/dev_run_once.py) skips the scheduler
wait. It can run ATS, Workday, niche, and JobSpy through their real bounded production paths and
embeds inline. It delivers only when `DEV_DELIVER=1` is explicitly set; the safe default is
ingest-only with both global and per-source delivery disabled.

```
$env:DEVELOPMENT_MODE='1'
$env:DEV_DELIVER='1'
.\.venv\Scripts\python.exe tests\manual_tests\dev_run_once.py ats,workday,niche,jobspy 2
```

The optional first argument is a comma-separated source list. The optional number controls India
boards per registry-backed ATS/Workday kind; JobSpy remains fixed to two bounded scheduler ticks
and niche to one bounded tick unless its explicit drain constant is changed. The script uses a
six-hour retry-sweep window so an E2E run exercises newly fetched jobs rather than an old backlog.

Safety controls are explicit:

- `DEV_DELIVER=1` enables the final bot/Telegram pass;
- `DEV_RESET_CACHES=1` clears only the local dev seen caches for a cold-source replay;
- `DEV_RESET_DELIVERED=1` allows already-sent fresh dev jobs to be sent again.

For a delivery-disabled Workday coverage validation, the harness can freeze and drain the current
production board catalog while keeping the data plane isolated:

```powershell
$env:DEVELOPMENT_MODE='1'
$env:DEV_DELIVER='0'
$env:DEV_WORKDAY_PROD_CATALOG='1'
.\.venv\Scripts\python.exe tests\manual_tests\dev_run_once.py workday 76
```

This mode reads only the projected board identity fields from production Mongo, writes the frozen
snapshot under `temp_files/`, seeds those identities into the local SQLite registry, and writes
fetched jobs only to the dev database. It never constructs the production `Database` wrapper and
cannot deliver. Case variants for the same endpoint stay in one production-sized batch. If an
external board makes a long sweep restart necessary, set `DEV_WORKDAY_START_BATCH=N` to resume at
the printed one-based snapshot batch; earlier batches are not fetched again.

The harness's 15-job `DELIVER_LIMIT` applies only to its final retry sweep and is an operator safety
rail for a manual Telegram test, not a matching or production volume policy. Inline delivery of
newly ingested jobs follows the real production path. The final report therefore separates inline
jobs posted/accepted by the bot, personalized matches/outbox enqueues, and retry-sweep results.
Production still delivers every relevant, applicable job.

### Option B — the real worker

`./.venv/Scripts/python.exe main.py` with the env above. Structured sources fire on their
interval (ATS every 2 min and Workday every 10 min, each draining a bounded batch and gated
further by every board's `next_poll_at`) and delivery every 15 min — good for watching
steady-state, slow for a first look.

---

## Dev vs prod freshness gate

| | Prod | Dev one-shot |
|---|---|---|
| `Config.MAX_DELIVER_AGE_HOURS` | **24h** | **6h** (set by the script) |

The freshness gate is why you may see "ingested N, delivered few": delivery only pushes jobs
published within the window. The one-shot intentionally keeps the window narrow so its delivery
stage validates what was just fetched.

---

## What to watch

Canonical log events (filter by `run_id`):

- **`source_run_complete`** — fetched, per_platform, unique, duplicates,
  per_experience, fetch_ms, pipeline_ms.
- **`pipeline_ingest_complete`** — candidates / written / deduped / reposts / embedded /
  dropped_scam / dropped_malformed.
- **`delivery_batch_pushed`** — jobs accepted by the bot plus its matched/enqueued/failed counts.
- **`delivery_run_complete`** — considered / delivered / failed.
- **Metrics** — `http://127.0.0.1:9109/metrics` (only when running `main.py`).

---

## Gotchas ("ingested N, delivered few")

1. **Freshness gate** (above) — the most common cause.
2. **Role admission** — your dev user needs current role vectors and a reviewed calibration
   artifact. `matching_ready=false` blocks the user even while new admission is in shadow; that
   proves fail-closed safety, not matching quality.
3. **Bot must be up** for delivery to land (else `delivery_post_failed` in the feed logs). For
   ingest-only, set `DELIVERY_ENABLED=0`.
4. **Per-user dedup** (bot side) — a re-run will not normally re-send the same job; use the
   explicit dev reset only when that is the test you intend.
5. **ETag/304 cache** — a re-fetch of an unchanged board returns empty (correct prod behavior);
   the one-shot clears ETags so dev re-runs get fresh data.

---

## Cleanup

`data/registry.db*` is git-ignored and throwaway — delete to rebuild. The one-shot script is a
dev helper, not part of the app.

---

## Delivery-disabled discovery coverage

Use the comparator before the E2E harness when changing discovery queries. It calls fetch-only
source functions, does not open Mongo/SQLite, and cannot invoke the pipeline or bot:

```powershell
.\.venv\Scripts\python.exe tools\compare_discovery_coverage.py `
  --path indeed --hours 6 --broad-results 200 --residual-limit 12 `
  --output temp_files\coverage-indeed.json --execute
```

Its report is valid only when `measurement_valid` is true. `proxy_error`, refusal, parser breakage,
or Naukri failover invalidates the affected comparison instead of being counted as zero yield and
returns a non-zero process exit code. Use `--use-configured-proxy --configured-proxy-index N` for
LinkedIn/Naukri without exposing a proxy URL in shell history.

For server-safe depth validation, rotate small residual batches instead of issuing every query in
one run:

```powershell
.\.venv\Scripts\python.exe tools\compare_discovery_coverage.py `
  --path linkedin --location "Bengaluru, India" --use-configured-proxy `
  --residual-offset 12 --residual-limit 6 --execute
```

### Reproducible new-title windows

Take an all-processed dev snapshot immediately before and after a delivery-disabled adapter run,
then diff them. This distinguishes genuinely new titles from old unreviewed corpus rows:

```powershell
.\.venv\Scripts\python.exe tools\export_calibration_corpus.py `
  --target dev --ignore-freshness --output temp_files\corpus-before-test-only.jsonl

.\.venv\Scripts\python.exe tools\diff_calibration_corpus.py `
  --before temp_files\corpus-before-test-only.jsonl `
  --after temp_files\corpus-after-test-only.jsonl `
  --output temp_files\corpus-new-titles-test-only.jsonl
```

If a workstation's local DNS cannot resolve Atlas SRV records, the exporter alone accepts
`--dns-server`, or explicit public `--mongo-seed-hosts` plus `--mongo-txt-options`, and a bounded
`--server-selection-timeout-ms`. These are process-local diagnostic overrides: never print or pass
the credential URI, and do not treat them as production configuration. The manifest records which
connection mode and timeout were used.

### Interpreting proxy and niche results

The harness reports configured proxy endpoints by stable labels only. An endpoint is not proven
usable because its tunnel process says it is online: it must complete a board request. If one
endpoint succeeds and others reach three transport errors, the pool benches only the failing
devices and continues Indeed plus any healthy proxy capacity. Count such a board observation as
invalid/incomplete, never as evidence of zero jobs.

For niche, distinguish a parser failure from temporary network weather before changing selectors
or slugs. Probe one established target through `_unstop_page`, `_cutshort_page`, and
`_internshala_page`; a healthy `ok=true` response with parsed rows proves the source contract. Then
rerun a bounded delivery-disabled adapter tick. On 2026-09-06 the direct probes returned 30/50/50
rows and the real retry completed 12/12 targets, confirming recovery without a code or vocabulary
change.
