# Board registry & scheduler

The feed polls tens of thousands of ATS/Workday boards. It does this without hammering the
shared M0 Atlas cluster and without a thundering-herd of due boards, via a **two-store model**
plus a **Hybrid Priority Scheduler (HPS)**.

This page describes the ATS/Workday board registry that exists today. The accepted multi-domain
work extends the same principles to JobSpy/niche query targets without forcing all schedulers into
one table. See [multi-domain-source-expansion-plan](archive/multi-domain-source-expansion-plan.md).

Files: [`src/registry/db.py`](../src/registry/db.py) (SQLite connection + schema),
[`src/registry/boards.py`](../src/registry/boards.py) (operations: due reads, batched writes,
bootstrap, reconcile), [`src/registry/tiering.py`](../src/registry/tiering.py) (the pure HPS
logic), [`src/registry/outcomes.py`](../src/registry/outcomes.py) (typed result vocabulary),
[`src/registry/health.py`](../src/registry/health.py) (bounded provider/device health), and
[`src/registry/catalogs.py`](../src/registry/catalogs.py) (startup manifest adoption).

---

## The two-store model

| | Mongo catalog (`ats_boards` / `workday_boards`) | SQLite engine (`data/registry.db`) |
|---|---|---|
| Role | Durable **identity** + catalog membership | Hot board/listing/detail/scan/maintenance state and leases |
| Survives box wipe? | Yes | No (re-bootstraps from catalog) |
| Written by | BigQuery / Common Crawl tools, from a laptop | Continuous dispatcher, registry reconciliation, and durable maintenance |
| On the Atlas connection cap? | Yes (rarely touched) | **No** — off-cluster entirely |
| Direction | Read-only *input* to the registry | Never writes back to Mongo |

The durable catalog is the system of record for *which boards exist*; the SQLite file is the
live engine for *when to poll each one*. The registry reads the catalog to bootstrap/reconcile
and **never writes back** — discovery writes Mongo, the box's polling never does. This keeps
thousands of `next_poll_at` updates per hour off the free-tier cluster.

> The SQLite file **must live on a Docker volume** in prod (`registry_data:/app/data`). A
> redeploy without it wipes the schedule; the box then re-bootstraps from the catalog (safe,
> but re-warms the whole poll schedule). See [ci-cd-and-deploy](./ci-cd-and-deploy.md).

**Concurrency model.** SQLite is single-writer, so a process-wide `RLock` serializes registry
transactions. The continuous dispatcher makes short atomic claims before network I/O and short
completion/retry writes afterwards; workers never hold the SQLite lock across a request. Detail,
scan-generation, provider-health, rate-token, and maintenance leases use the same rule. Timestamps
are Unix epoch seconds so a due query such as
`WHERE is_active=1 AND next_poll_at <= :now` remains one indexed comparison.

---

## The Hybrid Priority Scheduler (HPS)

`tiering.py` is pure — no I/O, no DB, no clock passed in. Two independent axes decide a board's
next poll.

### Axis 1 — HPS score → pace queue

```
HPS = 1 + velocity + hiring_window + tech_heavy   (clamped 1–5)
```

- **velocity** (`compute_job_velocity`): 0 if the board yielded no India-tech jobs, 1 for some,
  2 for 10+.
- **hiring_window** (`compute_hiring_window`): +2 if it yielded an India job within the last 7
  days.
- **tech_heavy**: +1 if the board is tech-heavy (≥30% tech *and* ≥5 tech jobs — computed by the
  adapters).

The score maps to **four pace queues** (not five tiers):

| HPS | Queue | Cadence (default) |
|---|---|---|
| 5, 4 | `fast` | `POLL_FAST_H` = 3h |
| 3 | `medium` | `POLL_MEDIUM_H` = 6h |
| 2 | `slow` | `POLL_SLOW_H` = 12h |
| 1 | `floor` | `POLL_FLOOR_H` = 24h |

Plus two special queues that HPS never returns directly:

- **`new`** — a probation board: gets a one-shot fast (`POLL_NEW_H` = 3h) check; HPS assigns its
  real queue after the first scrape.
- **`dormant`** — alive but yields no India jobs. Re-observed within 20h so a newly opened job
  still has time for retry, ingestion, matching, and delivery inside the 24h freshness window.
  Jitter is one-sided: it may spread work earlier, never later than the deadline.

### Axis 2 — typed outcome and health state

Every board/query records one of `changed`, `empty`, `not_modified`, `partial`, `failed`, or
`deferred`. `deferred` means no request was made and therefore does not advance the attempt or
failure clock. Complete query successes advance the coverage watermark. Failures follow the
bounded 5m → 20m → 1h → 6h → 12h → 20h retry ladder; 429 honors a later `Retry-After`; a first
404/410 is confirmed after about 6h and then observed weekly. Configuration failures are
quarantined until a new catalog generation releases them.

Fetch health never writes `is_active=0`. Membership belongs only to the provider catalog or an
explicit admin decision. Provider, device and phone-route health is stored separately in
`health_scopes`. Open phone circuits become one-request `half_open` probes after their cooldown.
The probe lease expires after two minutes, so a crash or a request that never reports a result
cannot strand a phone forever; candidate inspection is read-only and only the selected phone is
reserved. Transport failures rest a phone for 5, then 10, then at most 15 minutes, while a
board refusal rests only that phone/board route. The latest
observation per target is retained for a bounded five-minute evidence window, allowing the
one-unit dispatcher to prove a provider-wide schema/policy/transient failure across distinct
targets without letting one unlucky target open the breaker. A LinkedIn failure therefore cannot
pause healthy Indeed work in the same adapter.

### The single `next_poll_at` epoch

Both axes ultimately write **one field**: `next_poll_at`. The scheduler's only question is "who
is due?" — a single indexed query. No priority queues in memory, no cross-tick state. The tier
is stored for observability; the epoch is what's authoritative.

### Anti-thundering-herd

- **Deterministic ±10% jitter** (`jitter`), keyed on a stable md5 of the board id (Python's
  built-in `hash()` is per-process randomized, so md5 is used for cross-process stability). Two
  boards in the same queue don't come due at the exact same second.
- **`spread_offset`** — on a bulk seed (bootstrap or a big BigQuery batch), each board's first
  poll is offset by a deterministic value in `[0, window)` so 50k freshly-seeded boards trickle
  in over the window rather than all at once.

### The dormant self-prune

When a scrape yields no India jobs (`apply_result`, empty branch): increment
`probation_checks`. If the board had India recently (within 7d) it stays warm (HPS decays it).
Otherwise, after `POLL_PROBATION_CHECKS` (default 3) sustained empties — or if it's a
never-India probation board that's exhausted its window — it goes **`dormant`** (at most 20-hour
re-check). A board that had India long ago but not recently is let decay toward floor rather
than aggressively re-probed. Any India job at all resets `probation_checks` and re-tiers it
into a live queue.

---

## What a pace tier means when the queue is oversubscribed

A tier is a nominal interval, not a guarantee, and the difference matters once a matrix outgrows
its capacity. It does **not** mean the tiers stop working.

Targets are served **oldest `next_poll_at` first**. A `hot` target re-enters the queue 1h after
being served, a `fast` one 2h after. Under oversubscription every target waits the *same* extra
queue lag `L`, so:

```
hot polls every (1 + L)      fast polls every (2 + L)
solve:  H/(1+L) + F/(2+L) = capacity
```

Because `L` is shared, **the ratio between the tiers survives** — `hot` stays roughly 1.7×
more frequent than `fast`. An earlier model of `effective = max(tier, sweep)` was wrong: it
collapsed both tiers into one number and made it look as though the tiers were cancelled.

Worked from LinkedIn's measured 58% hot share, 1,752 targets:

| | queue lag `L` | hot | fast |
|---|---|---|---|
| 1 phone (623 polls/h) | 1.47 h | 2.47 h (9.7×/day) | 3.47 h |
| 2 phones (1,020 polls/h) | 0.42 h | **1.42 h (16.9×/day)** | 2.42 h (9.9×/day) |

**So nothing polls at the nominal 1h.** `hot` means "first in line", not "hourly". That is still
the right behaviour for the product: a target is `hot` *because* it keeps producing, so the jobs
concentrate in the queries polled most often, and widening a matrix costs the QUIET tail its
frequency first.

## Bootstrap & reconcile (event-driven sync)

`main.py` wires two operations, both gated on the source being enabled:

### Bootstrap and deliberate cold recovery (`bootstrap_from_mongo`)

Runs at startup and is a no-op when the table is populated. An empty production table with a
non-empty catalog raises `cold_registry_detected` unless the one-shot
`REGISTRY_ALLOW_COLD_RECOVERY=1` authorization is present. Authorized recovery streams catalog
rows into SQLite in batches of 500, treats legacy negative `has_india` as unknown, preserves
catalog-inactive rows, clears old validators, and releases active first visits deterministically
at 1,800/hour. First visits are interleaved by upstream host (ATS vendor, or Workday host): a
vendor's k-th of n boards is due at k/n of the recovery window. Before 2026-09-26 they were released
in `_id` order, so the first ~3,900 due boards were all Ashby (`as:*`) and every other vendor waited
behind one host's in-flight limit. Each bounded ATS board claim reserves at least 25% of its slots for ordinary
productive/retry work rather than allowing recovery to monopolize the lane. At 43,201 active ATS
boards the projected first sweep exceeds 24 hours and
recovery fails visibly instead of stretching the freshness promise. An `in_progress` marker makes
an interrupted bootstrap resumable.

A versioned India-classification change uses the same bounded recovery lane once. Complete
observations clear `recovery_pending`; ordinary restarts preserve the exact learned schedule.

### Reconcile (`reconcile_from_mongo`)

Runs on an interval (`REGISTRY_RECONCILE_H`, default 6h). This is what lets a **BigQuery/CC
refresh** (which updates Mongo from a laptop) reach the running server with **no manual step**:

- **Cheap fingerprint gate.** It first computes a catalog fingerprint — preferring the explicit
  `registry_meta.<coll>_version` stamp the discovery tools write (precise, O(1)), falling back
  to the document count. If the fingerprint is unchanged since the last reconcile, it returns
  immediately. So the heavy full diff runs **only when the catalog actually changed**; a routine
  tick is near-free.
- **On change:** ADD boards new in Mongo (as `new` probation, first poll spread across
  `REGISTRY_SEED_SPREAD_H` so a big batch doesn't all come due at once), RETIRE boards dropped
  from Mongo (`is_active=0`), and LEAVE existing boards' polling state untouched.
- **Capacity admission before mutation.** An ATS candidate with more than 43,200 active boards is
  rejected before inserts, reactivations, retirements, identity updates, or fingerprint writes.
  The retained SQLite schedule therefore remains the exact last-known-good generation and the
  unchanged rejected fingerprint is reconsidered on the next durable reconciliation. This is the
  same 24-hour/1,800-first-visits-per-hour boundary used by deliberate cold recovery. Workday is
  not assigned an invented board-count limit; it remains governed by the shared dispatcher.
- **Truncation guard.** Retirement is skipped if the catalog looks truncated (< 50% of the
  known board count) — a half-written import can't nuke the registry.

> **A recurring full migration is explicitly rejected.** The sync is event-driven
> (bootstrap-if-empty + fingerprint-gated reconcile), not a periodic "re-import everything."
> There is also an `upsert_seed` path for direct BigQuery seed rows that preserves polling state
> and releases a configuration quarantine when a changed catalog reasserts the board.

### Workday case duplicates

The Workday catalog can hold one career site under several letter cases (release soak: 49 of 176
rows, for example `amgen/Careers` and `amgen/careers`). Workday serves both paths, so every copy
was polled and walked separately. `dedupe_workday_case_duplicates()` keeps one active board per
(host, tenant, site) compared case-insensitively: an already-active board first, then the latest
success, then the most India jobs. The others become `is_active=0, last_status='duplicate'`; they
are never deleted. It runs after bootstrap and on every reconcile, including an unchanged catalog,
and reconcile never re-activates a `duplicate` row. If the kept board is retired, a duplicate
takes over with a recovery visit, so the career site is not lost.

### Code-defined provider manifests

Niche, JobSpy, and Wellfound catalogs are adopted before their first target is claimed and then
reconciled on a durable six-hour boundary.
Each real provider has its own minimum size, required query kinds, version, fingerprint, and
generation in `provider_catalogs`. Adoption is atomic. An unchanged version is a zero-write
no-op; the same version with different contents is rejected; an invalid candidate retains that
provider's last-known-good generation without blocking other providers. Adapter hot paths only
claim work and record results—they never add or retire catalog members.

### Aggregator scan generations

Paginated aggregators share the durable state machine in
[`registry/scans.py`](../src/registry/scans.py). Only page one/cursor zero remains a recurring
catalog target. When it becomes due, the registry creates one non-overlapping generation and one
work row. Each successful full page replaces that row with the next provider-specific continuation;
a short/empty page closes the generation. A process death resumes from the lease instead of
restarting the whole query or independently scheduling every deep page.

The contract currently covers LinkedIn, Indeed, Naukri, Internshala, Unstop, Cutshort, and
Wellfound. Wellfound uses separate broad-India and official-role lanes over the same generation
state, with weighted 5:1 service and one request start every 30 seconds. It is
claimed by the [continuous dispatcher](continuous-source-dispatcher.md). Failed continuations back
off independently and end in an explicit incomplete terminal state after the bounded attempt rail.
The next recurring due time remains anchored to the root's intended cadence, not completion time,
so slow work is visible as overdue rather than silently drifting its schedule.

Completed/incomplete generations and their terminal page rows are restart/debug history, not the
recurring schedule. `registry_work_purge` retains them for two days, then runs every six hours and
deletes at most 20,000 rows in separately committed 500-row batches, children before parents. A
five-second wall-time cap keeps each run short. It never touches a row whose generation is still
active. `detail_work` is different: its terminal rows are the durable duplicate barrier and are
not part of this cleanup.

### Durable maintenance schedules

Six-hour and daily housekeeping no longer belong to APScheduler's process-relative clock. The
`maintenance_tasks` table holds the anchored due boundary, success history, bounded failure retry,
and fenced short lease. One 30-second low-priority pump runs at most one due task; missed pump ticks
or deploys cannot erase debt. Catalog adoption and the first exact metrics snapshot remain
boot-critical. Full contract: [durable maintenance and provider observability](durable-maintenance-and-provider-observability.md).

---

## Design decisions & rationale

- **Two stores because M0 is the constraint.** The hot work loop would blow the free-tier Atlas
  connection cap; SQLite absorbs it locally. Mongo keeps only durable identity, so a box wipe
  loses nothing that can't be re-bootstrapped. The registry is ~25 MB — *not* the M0 strain (the
  retained job documents and their indexes are — see [data-model](./data-model.md)).
- **One `next_poll_at`, one due-query.** Collapsing both scheduling axes into a single indexed
  epoch keeps the scheduler dumb and cheap — no in-memory priority structures to get out of sync
  ("strong seams, dumb fillings").
- **HPS over a fixed backoff ladder.** The earlier 5-tier backoff was replaced by HPS's
  3-live-queues + probation/dormant because it reacts to *observed India-hiring behavior* (did
  this board actually post India-tech jobs recently?) rather than a static schedule. See
  [decisions-log](./decisions-log.md).
- **Discovery is recall-first; cadence adapts without deleting membership.** Discovery grabs
  every board with no geo/rank hard-filter; the `is_india` job filter plus the dormant tier keep
  quiet boards cheap while still observing them before the freshness deadline.
- **Deterministic jitter + spread offsets.** A bulk seed of 50k boards must not create a
  synchronized poll spike. md5-keyed determinism means the spread survives process restarts.
- **Fingerprint-gated reconcile.** Diffing the whole catalog every 6h would be wasteful when it
  changes ~quarterly. The version stamp makes the common case a no-op.
- **Query vocabularies have the same warm-state guarantee.** Provider manifests perform
  idempotent add/preserve/retire reconciliation without resetting target cadence/history.
- **Capacity is part of coverage correctness.** A role query that remains overdue beyond the
  freshness SLA is not real coverage. Query scheduling will measure marginal unique yield, role
  supply gaps, request/proxy cost, and queue lag rather than instantiate every role × city pair.
