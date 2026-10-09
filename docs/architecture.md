# Architecture

> **Implementation status (2026-09-21):** categories and local embeddings are absent. Structured
> ingestion now resolves the versioned location, publication-time, and source-identity contracts
> documented in [job truth contracts](job-truth-contracts.md) before costly processing. Coverage
> coverage backbones are implemented but not deployed. Structured requests now
> run through the [continuous source dispatcher](continuous-source-dispatcher.md).

The feed is a long-lived worker process ([`main.py`](../main.py)) that ingests India-relevant
jobs from many domains, rejects scams and evidence-backed repeats, and hands them to the bot.
Maintenance, delivery retries, RSS, and rollback work use APScheduler's bounded blocking pool.
Structured acquisition uses one globally bounded continuous dispatcher plus one writer.

---

## The four-stage flow

```
        ┌──────────┐   ┌──────────┐   ┌──────────┐   ┌──────────┐
 fetch  │ adapters │ → │ pipeline │ → │  enrich  │ → │ delivery │  push
        └──────────┘   └──────────┘   └──────────┘   └──────────┘
            RawJob        jobs:            jobs:          POST
                        processed        processed      /job-alert
                       (structured)     (RSS path)
```

1. **Fetch** — a [source adapter](./sources-and-adapters.md) pulls `[RawJob]` from a platform.
   Fetch-only with one explicit exception: providers that require mandatory job detail first
   persist small continuation records in the local SQLite `detail_work` ledger. The bounded
   list/detail flow is documented in [bounded discovery and details](./bounded-discovery-and-details.md).
   Adapters still do not write Mongo or push.
2. **Ingest** — [`pipeline.ingest`](./pipeline-and-filtering.md) runs cheap source-truth gates,
   one bulk novelty lookup, scam rejection, deterministic normalization/evidence extraction, and
   exact listing/revision writes. It is the **single writer** of structured `jobs`; no semantic
   model runs on the feed. Structured jobs land `status="processed"`.
3. **Enrich** — only the RSS path uses this. The discoverer writes `status="pending"` jobs; the
   [enrichment worker](#the-rss--enrichment-path) fills them in and flips them to `processed`.
4. **Deliver** — the [delivery worker](./delivery.md) is the **single pusher**: it polls
   `processed + undelivered + eligible + source-policy-fresh` jobs and POSTs them to the bot.

### Components talk only through `jobs.status`

`pending → processing → processed → (delivered)`. No component calls another directly across the
fetch/deliver boundary — they coordinate entirely through the shared `jobs` collection. This is
the core decoupling: **single writer** (only the pipeline writes `jobs`), **single pusher** (only
the delivery worker pushes).

---

## The scheduler (`main.py`)

| Job | Trigger | Executor | Gate |
|---|---|---|---|
| Structured source dispatcher | continuous durable due-work loop | shared request pool + one writer | `DISPATCHER_ENABLED` and per-source `*_ENABLED` |
| RSS discoverer | every 20 min | async | `RSS_ENABLED` (default on) |
| Enrichment loop | foreground async | — | `RSS_ENABLED` |
| Delivery worker | every 15 min | blocking pool | `DELIVERY_ENABLED` |
| Registry reconcile | `REGISTRY_RECONCILE_H` | blocking pool | ATS/Workday enabled |
| Janitor | every 24h | blocking pool | always |

At boot: `Config.validate()` (aborts if required creds missing), start the `/metrics` server,
bootstrap/reconcile the SQLite catalogs, start the continuous dispatcher, then start the scheduler. If
`RSS_ENABLED`, the enrichment loop runs as the **foreground task** that keeps the process alive
(if it returns, the process — and the scheduler — dies, so its errors are caught *inside* the
loop and retried). If RSS is off (structured-only run), the process idles on
`asyncio.Event().wait()` to keep the scheduler alive.

The aggregator manifests are source-native rather than role-query matrices: Naukri departments,
Indeed's blank India stream, LinkedIn geographic shards, Internshala's native taxonomies,
Cutshort's official broad pages, and Wellfound's India ring plus official role residuals. See
[coverage backbones](coverage-backbones.md) and
[Wellfound/Zappyhire](wellfound-and-zappyhire.md).

Maintenance no longer uses process-relative six-hour/daily timers. Anchored due-times, fenced
leases, and the exact provider/work-lane snapshot live in the same named SQLite registry; see
[durable maintenance and provider observability](durable-maintenance-and-provider-observability.md).

---

## Per-source isolation & the circuit breaker

`run_source` ([`orchestrator.py`](../src/orchestrator.py)) runs one adapter fully isolated:

- **try/except around everything.** A broken adapter is caught, logged
  (`source_run_failed`), and recorded to `source_health` — it can never affect the other
  sources. It returns `None`, not an exception.
- **Circuit breaker.** Whole-adapter consecutive failures are tracked in `source_health`. After
  `CIRCUIT_FAIL_THRESHOLD` (3) failing runs, the breaker **opens**: `disabled_until = now +
  CIRCUIT_COOLDOWN_MINUTES` (60), and subsequent runs are skipped (`source_skipped_cooldown`) —
  no wasted fetches on a wedged source. Exactly **one admin alert** fires on the run that trips
  it (`send_source_down_alert`, via the bot's `/api/v1/admin-alert`); a later success resets the
  streak. See [observability](./observability.md).
- **Fail-open on infra errors.** Even `record_source_health` is wrapped — an alerting/health
  write failure must not break the run that triggered it.

Queue-backed adapters also expose `success`, `degraded`, or `deferred`. Provider-local failures
are persisted in SQLite and do not increment the shared adapter breaker; a LinkedIn outage must
not suppress Indeed. `deferred` means capacity prevented an attempt, so it is not failure
evidence. The durable `health_scopes` table holds provider/device/phone-route/contract state.

On success it records health, fans the pipeline stats out to [metrics](./observability.md), and
logs the canonical `source_run_complete` event (fetched, per-platform counts, uniqueness,
duplicates, per-experience counts, and timings). Category counters refer only to historical logs.

---

## Run correlation (`run_context`)

Every scheduled job enters a `run_context(job_kind)` ([`config.py`](../src/config.py)) that binds
a fresh 12-hex-char `run_id` for the whole run (orchestrator → pipeline → delivery, or one
enrichment/embed/discovery cycle). A logging `Filter` injects `run_id` + `job_kind` onto every
record, so no call site changes — you can filter an entire run's logs by one id.

**Thread-boundary correctness:** contextvars propagate across `await` and `asyncio.to_thread`,
but a **raw** `ThreadPoolExecutor` does not copy them. Two defenses: (1) `run_context` is entered
*inside* each scheduled job (which runs on the pool thread, so the var is set on the same thread
that reads it); (2) work dispatched to a raw executor (the ATS/Workday per-board fetch pools) is
wrapped with `in_current_context(fn)`, which re-applies a snapshot of `run_id`/`job_kind` in the
worker thread.

---

## The RSS / enrichment path

The RSS path is a **second, lighter ingestion path** that does **not** run the structured
gauntlet:

- **Discoverer** ([`src/discovery/discoverer.py`](../src/discovery/discoverer.py)) — reads active
  `rss_feeds` (Google-Alerts feeds), parses each (up to 8 concurrent, staggered) with
  `JobFeedParser` ([`feed_parser.py`](../src/discovery/feed_parser.py)), and writes the results
  **directly** as `status="pending"` jobs via `db.add_jobs`. Dedup is only the `_id` (URL md5)
  upsert — no `classify`, `scam`, `quality_tier`, or ledger. The feed parser cleans and validates
  URLs per platform and parses real published dates (fixing the RFC-822 `+0530` offsets that used
  to fall back to `now()`).
- **Enrichment worker** ([`src/enrichment/worker.py`](../src/enrichment/worker.py), extending
  `JobWorkerService` in [`service.py`](../src/enrichment/service.py)) — a continuous loop
  (foreground) that pulls pending jobs by a weighted-urgency matrix, locks each atomically
  (`pending → processing`), fetches content (**Jina** reader, rate-limited to ~19 rpm; iCIMS/
  Indeed go through the "Pigeon Claw" scraper), filters/compresses the text, extracts structured
  fields with **Groq** (`llama-3.1-8b-instant`, JSON mode, key-pool with cooldowns), stamps a
  `dedup_key`, and marks `processed`. It **does not push** — its `send_job_alert_to_bot` is an
  explicit no-op; delivery is the single pusher.

> **Why two paths?** Structured sources arrive clean and classifiable, so they run the full
> gauntlet synchronously. RSS entries are just title+URL, so they need an async
> fetch+LLM-extract stage before they're usable — a different rigor for a different input.

---

## Where the feed sits (two-service system)

```
   ┌───────────────── FEED (OCI, 1GB x86 box) ─────────────────┐
   │  adapters → pipeline → jobs (Mongo)  →  delivery worker    │
   │                     ▲                          │           │
   │        SQLite registry (local, off-Atlas)      │           │
   └────────────────────────────────────────────────┼──────────┘
                          │ shared Mongo `jobs`      │ HTTP POST /api/v1/job-alert
                          ▼                          ▼
   ┌───────────────── BOT (Render) ────────────────────────────┐
   │  durable hosted matching · pushed-event dedup · Telegram   │
   │  Telegram delivery                                         │
   └───────────────────────────────────────────────────────────┘
```

- The feed runs on an **OCI Always Free x86 micro** server (x86_64, 2 vCPUs with only 1/8 OCPU
  guaranteed, 1 GB RAM, **2 GB swap**); the bot runs on **Render**. Every limit and its measured
  usage is in [infrastructure-limits](./infrastructure-limits.md).

  The swap is what makes 1 GB workable, and it changes which failure to watch for. With swap the box does not usually OOM-kill; it slows down. On a small shared core that shows up as work units taking longer and durable due age increasing, not as a crash — so **memory pressure here presents as a latency problem**, and the things to read are work-unit duration and queue due age rather than only a kill counter.
- They share the **MongoDB `jobs`** collection and communicate over **HTTP**
  (`POST {BOT_SERVICE_URL}/api/v1/job-alert`, bearer `WORKER_API_KEY`).
- The feed **delivers**; the bot **matches, orders, and dedups per user without a count cap**. See
  [delivery](./delivery.md).

---

## Design decisions & rationale

- **Single writer / single pusher.** Exactly one component writes `jobs` (the pipeline) and one
  pushes to the bot (delivery). This removes the class of bugs where two paths disagree — the old
  in-fetcher push was removed for this reason.
- **Coordinate through `jobs.status`, not calls.** Stages are decoupled through the DB, so any
  stage can be scaled, retried, or turned off without the others knowing. Status is the contract.
- **Per-source isolation + circuit breaker.** One flaky board must not take down ingestion, and a
  persistently-failing source must stop wasting fetches and page an admin exactly once.
- **Fail-open on infra.** Health writes, alerts, embeddings, and the metrics server are all
  best-effort — an observability/infra failure never breaks the pipeline run.
- **`run_id` via contextvars.** One correlation id threads a whole run's logs across await and
  thread boundaries with zero call-site plumbing — the raw-executor wrap (`in_current_context`)
  is the one place this is non-obvious, and it's deliberate.
- **One bounded acquisition pool.** Structured adapters no longer create nested request pools.
  The dispatcher applies a global 32-request ceiling, persisted route start budgets, a 32 MiB
  decoded-data reservation, a two-result handoff, and one writer. The scheduler's five-thread
  pool now serves maintenance/RSS/delivery and the explicit dispatcher-off rollback path.
