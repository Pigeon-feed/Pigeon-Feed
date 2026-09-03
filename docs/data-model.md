# Data model

The feed persists to two stores. **MongoDB Atlas** is the shared, durable system of record
(also read by the bot). **A local SQLite file** is the hot polling state for the board
registry — see [registry-and-scheduler](./registry-and-scheduler.md). This page documents the
Mongo collections ([`src/database/schemas.py`](../src/database/schemas.py),
[`src/database/db.py`](../src/database/db.py)) and the SQLite tables
([`src/registry/db.py`](../src/registry/db.py)).

> **Premise correction (important).** The registry is *not* the strain on the free-tier M0
> Atlas cluster — it is a ~25 MB SQLite file that never touches Atlas. The pressure on M0 is
> the **`jobs`** collection: every job carries a 384-dim embedding (~1.5 KB BinData) and is
> held for the TTL window. That is why `jobs` has a short 10-day TTL and the registry lives
> off-cluster.

---

## MongoDB (`content_pipeline` database)

The `Database` class is a singleton (`__new__`-based) that opens one `MongoClient`, pings on
first connect (warns but does not crash on failure — lazy retry), and creates all indexes.

### `jobs` — the job corpus (`JobSchema`)

The pipeline is the **single writer** of this collection. Key fields:

| Field | Type | Notes |
|---|---|---|
| `_id` | str | md5 of the job URL (stable dedup identity). |
| `title`, `company`, `location`, `job_type` | str | Normalized display fields. |
| `job_url` | str | Direct apply link. |
| `source_url` | str | Original source tag (debugging). |
| `source` | str | Origin domain/platform, e.g. `greenhouse`, `naukri.com`. Drives `quality_tier`. |
| `category` | str | One of the 8 tech categories (see [pipeline-and-filtering](./pipeline-and-filtering.md)). |
| `published_time` | datetime \| **None** | **Real posted date or `None`** — never `now()` as a guess. Drives the freshness gate. |
| `experience_required` | str \| None | Normalized band. |
| `dedup_key` | str | Fuzzy `company + normalized-title + location` key (location included so multi-location roles stay separate). |
| `quality_tier` | str | Source-trust label: `verified_ats` \| `likely_real`. |
| `embedding` | bytes \| None | 384-dim `bge-small-en-v1.5` vector as BSON BinData float32. Written INLINE by the pipeline, before the row is inserted. |
| `embedding_status` | str | `pending` \| `done` \| `failed`. Normally `done` on insert; `pending` only when inline embedding failed, for the retry sweep. |
| `status` | str | `pending` → `processing` → `processed` → (`failed`). Drives the pipeline handoff. |
| `delivered` | bool | `True` once the delivery worker has pushed it (or `True` at write time if the source is ingest-only). |
| `first_seen` | datetime | Earliest ingest of this role. |
| `repost_count` | int | **Legacy** — repost memory now lives in `seen_jobs`. |
| `expireAt` | datetime | TTL anchor: created + 10 days (`_RETENTION_DAYS`). |

**Indexes** (`_create_indexes`): `(status, published_time)`, `(status, processing_started_at)`,
`(status, location, job_type)` sparse, `(status, category)`, `(dedup_key)` sparse,
`(status, delivered)` (delivery poll), and the **TTL index** `(expireAt)` with
`expireAfterSeconds=0` — Mongo deletes each job when `now > expireAt`. This TTL replaced the
old `clear_expired_jobs` janitor cron (that method survives but is superseded).

### `seen_jobs` — the gap-aware repost ledger

A tiny collection that **outlives the shorter `jobs` TTL**, giving the pipeline repost memory
without keeping whole job docs around. Keyed by `dedup_key`. Written by `dedup_and_ledger`
(best-effort): for every key seen in a run it upserts `{last_seen: now}`,
`$inc repost_count`, `$setOnInsert first_seen`. A separate **TTL index on `last_seen`**
(`SEEN_TTL_DAYS`, default 60d) forgets a key not seen for that long, so its next appearance
counts as new. The gap logic itself (drop within `LEDGER_GAP_DAYS`, keep after) lives in
`dedup_and_ledger` — see [pipeline-and-filtering](./pipeline-and-filtering.md).

### `source_health` — per-source health + circuit breaker

One doc per source (`_id = source name`). `record_source_health` upserts `last_run`, `ok`,
`counts`, `error`, `consecutive_failures`, and `disabled_until`. On success it resets the
failure streak and clears cooldown; on the run where `consecutive_failures` reaches the
threshold it sets `disabled_until = now + cooldown` and returns `tripped: True` so the
orchestrator fires exactly one admin alert. `is_source_in_cooldown` gates the next run.

### `rss_feeds` — RSS discovery inputs (`RssFeedSchema`)

`_id` = feed URL, plus `search_query`, `platform`, `category`, `is_active`. Populated by the
`tools/` RSS helpers (see [board-discovery](./board-discovery.md)); read by the RSS discoverer.

### `ats_boards` / `workday_boards` / `oracle_boards` — the durable board catalog

**Mongo is the durable catalog; SQLite is the live engine.** These collections are the
system of record for board *identity* and the `has_india` signal — they survive a box wipe.
The offline discovery tools (BigQuery, Common Crawl) and the ATS/Workday registry probes write
here with `$setOnInsert` (never delete). The SQLite registry bootstraps and reconciles *from*
these collections and **never writes back**. Board `_id`: ATS = `"{ats}:{slug}"`,
Workday = `"{tenant}/{site}"`.

### `registry_meta` — catalog version stamps

Small key/value docs (`_id: "ats_boards_version"`, `"workday_boards_version"`) carrying an
integer `version`. The discovery tools bump this on every write; the registry reconcile uses
it as a **cheap fingerprint** so the heavy full diff runs only when the catalog actually
changed. (Note: there is also a `registry_meta` **table** inside SQLite — same idea, separate
store — that caches the last-reconciled fingerprint.)

---

### `detail_status` — a row that still owes its job description

`pending | done | unavailable | (absent)`. Set when a source needed a second request to place the
experience and could not make it — a slow or benched proxy, a refused detail fetch.

It exists because **an unknown experience is not neutral**: the bot's scorer reads it as
match-all, so the job is delivered to a fresher and a ten-year engineer alike. Nothing used to
revisit those rows — the structured sources set `needs_enrichment = False`, so the RSS worker
skips them by design, and a row kept its unknown experience for its whole 14-day life. Measured
on identical code minutes apart: **85.0% of jobs banded on a healthy proxy, 65.3% when it was
benched.**

`src/pipeline/enrich_detail.py` settles the debt on a 4-minute sweep, and the delivery worker
holds a `pending` row for `DELIVER_DETAIL_GRACE_MINUTES` before sending it anyway. `done` means
the description was READ — including when it genuinely states no requirement, because re-reading
it would never change that. `unavailable` means there is nothing to fetch (no id, or a 404/410).

**Absent means nothing was ever owed**, which is every other source, so any query filtering on it
must tolerate a missing field.

## SQLite registry (`data/registry.db`)

WAL-mode, single cached connection, a process-wide `RLock` serializing all access. Two
board tables plus a meta table. Timestamps are **Unix epoch seconds (INTEGER)** so the due
query `next_poll_at <= :now` is a plain indexed comparison.

### `ats_boards`

Identity: `id` (PK), `ats`, `slug`, `company_name`, `board_url`.
Polling state (shared with `workday_boards`): `total_count`, `india_count`, `has_india`,
`is_blocked`, `is_active`, `last_india_seen`, `last_checked_at`, `last_status`,
`consecutive_failures`, `probation_checks`, `poll_tier`, `etag`, `next_poll_at`, `added_at`,
`source`. Index: `ix_ats_due (is_active, next_poll_at)`.

### `workday_boards`

Identity: `id` (PK), `host`, `tenant`, `site`, `company_name`. Same shared polling columns.
Index: `ix_wd_due (is_active, next_poll_at)`.

### `oracle_boards`

Identity: `id` (PK), `host`, `site`, `company_name`. Same shared polling columns.
Index: `ix_orc_due (is_active, next_poll_at)`.

Oracle Recruiting Cloud gets its own table for the same reason Workday does: a board is a
**(pod host, career-site number)** pair, and an identity that does not fit `ats_boards`' single
`slug` column has to say so rather than smuggle a compound key through it. Note there is no
`tenant` — ORC's pod host already carries the customer, so the pair is shorter than Workday's
triple. Added 2026-08-29; see
[sources-and-adapters](./sources-and-adapters.md#oracle-adaptersoraclepy--sourcesoraclepy).

### `registry_meta`

`(key, value)` — e.g. `ats_catalog_fp` / `workday_catalog_fp` / `oracle_catalog_fp`, the
last-reconciled Mongo catalog fingerprint.

---

## Design decisions & rationale

- **Two stores, one authority each.** Durable identity lives in Mongo (survives box wipes,
  written by BigQuery/CC from a laptop); hot poll state lives in SQLite (thousands of
  `next_poll_at` writes per hour that would otherwise hammer the M0 connection cap). The
  registry treats Mongo as read-only input. See [registry-and-scheduler](./registry-and-scheduler.md).
- **`published_time` is real-datetime-or-`None`, never `now()`.** The freshness gate is only
  meaningful if dates are truthful. A source that can't supply a real date leaves it `None`,
  and such jobs are stored (corpus/dedup) but never delivered. This is a hard guardrail — see
  [sources-and-adapters](./sources-and-adapters.md).
- **TTL on the doc, not a cron.** `expireAt` + a Mongo TTL index makes retention self-managing
  and removes a moving part. Retention was cut 14 → 10 days because repost memory moved to the
  longer-lived `seen_jobs` ledger, so the `jobs` docs don't need to live as long.
- **Embeddings as BinData, local model.** float32 BinData is ~3× smaller than a raw array, and
  a local `bge-small-en-v1.5` (fastembed ONNX) keeps the 1 GB ARM box under budget with no vector-DB
  dependency — matching is in-app cosine on the bot side. See [pipeline-and-filtering](./pipeline-and-filtering.md).
- **`quality_tier` is source-trust only.** The old `verified/likely/low/ghost` scheme and its
  brittle ghost heuristics were retired; the field now carries just `verified_ats` /
  `likely_real`. See [decisions-log](./decisions-log.md).
