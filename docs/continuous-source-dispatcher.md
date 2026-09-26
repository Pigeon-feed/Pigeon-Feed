# Continuous structured-source dispatcher

> **Status (2026-09-24):** implemented and locally verified; not deployed. Coverage-backbone
> expansion and provider-first production gauges are later phases.

Structured source acquisition is no longer a set of overlapping APScheduler ticks. One process
owns admission for ATS, Workday, niche aggregators, Indeed, LinkedIn, Naukri, and mandatory detail
requests. The entry point is [`ContinuousDispatcher`](../src/dispatch/continuous.py), started by
[`main.py`](../main.py) when `DISPATCHER_ENABLED` is true.

## One work unit

The dispatcher admits one durable unit at a time:

- one small ATS board visit from [`registry/boards.py`](../src/registry/boards.py), or one durable
  Workday/Lever/SmartRecruiters listing page from
  [`registry/board_scans.py`](../src/registry/board_scans.py);
- one aggregator page/cursor continuation from [`registry/scans.py`](../src/registry/scans.py);
- one mandatory listing detail from [`registry/detail_work.py`](../src/registry/detail_work.py).

Every claim has a lease. A clean shutdown releases cached-but-not-started work immediately. A
crash makes it reclaimable after the lease. An admission refusal does not count as a source
failure. A fetch failure, parser outcome, pipeline failure, retry, and terminal discard remain
attached to the smallest durable unit instead of blocking a whole provider batch.

## Runtime flow

```text
SQLite due indexes
  -> deadline/service-gap/weighted lane selection
  -> route + byte admission
  -> shared request executor (max 32)
  -> two-result handoff
  -> one pipeline/parser/writer thread
  -> adapter commit settles scan/detail/board state
```

The request side and writer side are deliberately separate. Fetch workers never write Mongo.
Only the writer calls [`pipeline.ingest`](../src/pipeline/pipeline.py), then invokes the adapter's
`commit()` after the pipeline accepted the batch. This preserves the existing single-writer and
mark-seen-after-ingest guarantees.

The queue between them holds at most two fetched results. A shared 32 MiB decoded-data reservation
also covers admitted work until its result has been parsed and committed. Individual buffered HTTP
bodies use the stricter 8 MiB response limit in
[`sources/http_limits.py`](../src/sources/http_limits.py); bytes are charged as they are read and
the counter spans every subrequest in a work unit. An Ashby board visit reserves
`DISPATCH_ASHBY_DECODED_BYTES` (8 MiB), and that reservation is also its hard decoded limit. The
stream charges only what it keeps in memory: its peak working buffer (at most 2 MiB) plus the raw
size of each retained India-eligible row. Discarded foreign rows cost nothing. If retained rows
reach the limit, the rows already kept flow onward and the board records a visible
`partial` / `response_too_large` outcome. Lever's adaptive pages and Ashby streaming remain the
source-specific protection for unusually large boards.

Until 2026-09-26 an Ashby unit reserved the whole 32 MiB budget. It could start only when no other
unit in the process held a single byte. The release soak showed the cost: ATS ran in bursts 5-12
minutes apart, 7 ATS units ran in 34 minutes against 2,577 other units, and the lane managed about
35-40 boards/hour against more than 1,000/hour of demand.

## Fixed admission contracts

The values live in [`src/config.py`](../src/config.py):

| Scope | Contract |
|---|---|
| all request starts | at least 50 ms apart; at most 32 in flight |
| direct starts | 5.95 requests/second planning envelope |
| ATS vendor | 4 in flight; Lever 2; starts at least 250 ms apart |
| Workday tenant | 1 in flight; starts at least 250 ms apart |
| Indeed/Internshala/Unstop/Cutshort | 2 per provider; starts at least 250 ms apart |
| Wellfound | 1 in flight; one start per 30 seconds; broad/residual weights 5:1 |

### Wellfound role-lane capacity (open founder decision)

The 30-second Wellfound start gap is a fixed safety envelope (DataDome-protected site; no
production transport soak has been run yet), so it was not changed. Its capacity numbers:

- 120 Wellfound page starts per hour in total, shared by the broad and role lanes;
- the 5:1 weights give the role lane about 1/6 of the starts (about 20/hour), and its 150-second
  service gap guarantees at most about 24/hour when broad work is always ready;
- 515 official role roots on the 24-hour cadence need about 21.5 page-one starts per hour, before
  any continuation pages;
- after the release-soak cold start, 508 role pages were pending. With about 0-2.5 spare starts
  per hour, that queue cannot drain while the broad lane is busy.

The role lane uses all 120 starts per hour whenever the broad lane has nothing due (lanes without
ready work do not block others), so the shortfall shows mainly after cold starts and broad
generation boundaries. Options for the founder: raise the role weight (moves starts from broad to
role; total site traffic unchanged), shorten the role service gap, or accept a longer role cadence.
Shortening the 30-second gap itself needs production evidence that Wellfound tolerates it.
| each healthy phone | 1 in flight; 475 requests/hour plus the configured pace gap |
| phone work classes | dynamic LinkedIn-query/detail reservations plus a protected Naukri share |
| Naukri on each phone | its separate persisted per-route hourly safety cap |

Tokens and last-start times are claimed atomically through
[`health.claim_rate_bundle`](../src/registry/health.py). A global denial therefore cannot consume a
host/phone token. Phone and phone-route ceilings also keep a bounded rolling-start ledger, so a
fresh/full token bucket cannot exceed the stated hourly cap. A restart cannot forget an active
cooldown or obtain a fresh burst. The old shared adaptive throttle and half-speed restart ramp were
removed. A block or transport error cools only its proven provider, device, or phone-platform
route; healthy routes continue at their fixed safe contracts.

The total phone envelope is recomputed from healthy phones. Successful LinkedIn pages publish a
rolling detail-debts/page ratio. Together with open debt, recent completions, and oldest-debt age,
that ratio splits the LinkedIn share close to `1:k` search-to-detail starts. The controller never
removes the configured LinkedIn discovery floor or Naukri reservation. These are acquisition
capacity allocations, not limits on how many relevant jobs a user may receive.

## Fairness and schedule truth

[`registry/scans.py`](../src/registry/scans.py) turns every recurring aggregator target into a scan
generation. Page one is the only recurring root. Page two and later are continuation work owned by
that generation, not independently scheduled targets. One root cannot overlap itself, and a
restart resumes the outstanding continuation.

The selector combines:

1. the unit's durable due/deadline time;
2. a maximum service gap per lane, so a large queue cannot starve a smaller provider;
3. weighted virtual finish cost, including expected request time and decoded bytes.

A unit refused by a rate or route gate remains attached to its lane until the exact next-ready
time; it is not released and reclaimed in a polling loop. Other runnable lanes are inspected in the
same dispatcher cycle.

A unit refused only for decoded bytes is different, because bytes free up only when the writer
finishes other work. Such a unit moves to its lane's small waiter list
(`DISPATCH_LANE_BYTE_WAITERS`, 2 per lane) and the lane claims its next unit at once. One waiting
Ashby board therefore no longer stops Greenhouse, Lever and the other vendors behind it. Waiters are
retried oldest-first on every dispatcher pass. Once the oldest waiter has waited
`DISPATCH_BYTE_HOLD_AFTER_S` (2 s), the byte budget holds its amount free: other units may take
bytes only if enough remain for it, and only that waiter may use the held bytes. A large unit
therefore always runs within a bounded time, while for the first two seconds free bytes still go to
whatever fits. The hold follows the oldest waiter that is still short of bytes; a waiter paused by
a route gap does not keep bytes idle. When a lane's waiter list is full, the next byte-blocked unit
stays at the lane head as before. A clean stop releases every waiter's lease. Never-served lanes use their first-ready time for the service-gap guarantee,
so startup traffic cannot starve a newly introduced low-weight lane.

### Several starts per broker pass

A broker pass keeps selecting after a refusal, up to `DISPATCH_MULTI_START_ATTEMPTS` selections
(automatic = 2 x lanes). Before 2026-09-27 a pass started at most one unit, so a head refused by its
route (in-flight full, start gap not due) or by bytes ended the pass while other lanes could have
started; the load lab measured 10.4k -> 16-17k units/h on a cold start from this alone. Every start
still passes every admission gate: the refused head is parked with `blocked_until` and an empty lane
has `idle_until`, so neither is selected or claimed again in the same pass. A property test runs
the real token contracts under multi-start and checks Wellfound (one per 30 s, one in flight), each
phone (one in flight, 1.6 s apart), ATS vendor in-flight and 0.25 s gaps, and the global and direct
contracts at grant time. `DISPATCH_MULTI_START_ATTEMPTS=1` restores one start per pass.

### The writer: CPU duty, backstop, health and handoff

The single processor (writer) sleeps as required to keep its **own** CPU within
`DISPATCH_PROCESSOR_CPU_DUTY` (15%), measured with `time.thread_time()`. Until 2026-09-27 it used
`time.process_time()` at 10%, which charged the writer for every fetch thread, the broker and the
pusher; the load lab showed that alone capped the feed at about 4.5k units/h (15.1k/h with the
thread clock at 30 ms Mongo latency). Because the thread clock no longer limits the rest of the
process, a backstop pauses the writer (at most 2 s per unit) while the whole process used more
than `DISPATCH_PROCESS_CPU_CEILING` (0.5) CPU-seconds per second over the last minute; the OCI
host is burstable, so watch `feed_host_cpu_ratio{mode="steal"}` before raising either value.

The Mongo `source_health` document is written at most every `DISPATCH_HEALTH_COALESCE_S` (30 s)
per source while its (ok, outcome) repeats. A failure and every change are written at once, so the
breaker streak is identical; deferred writes are flushed when due and on stop. In dispatcher mode
nothing reads the document between writes (alerts and Grafana use the Prometheus gauges, which
still update per unit). The broker no longer blocks when the writer's two-slot handoff is full
(`DISPATCH_HANDOFF_PUT_TIMEOUT_S=0`): the finished fetch stays in flight and is handed over on
the next pass, 10 ms later. Every value here is Vault-readable; `CLOCK=process`, `DUTY=0.10`,
`CEILING=0`, `HEALTH_COALESCE_S=0` and `HANDOFF_PUT_TIMEOUT_S=0.1` restore the old behaviour.

### A fetch that raises

A fetch exception is a problem in our own code or an unexpected payload, not a provider verdict.
The unit backs off alone (`Unit.retry`): scan and board pages take their durable retry with an
attempt count and a dead state, plain recurring boards move `next_poll_at` back (60 s doubling to
1 h, never dead), and detail work uses its freshness-bounded retry. `scans.retry` is called with
`classify_provider=False`, so the provider breaker does not open because of our bug. A deploy stop
(`dispatcher_stopping`) and non-`Exception` errors are plain releases. Before this, the unit was
released with no backoff and claimed again at once: the load lab saw one page fetched 336 times
in 8.5 minutes. `feed_dispatch_fetch_exceptions_total{provider,lane,result}` counts every case
(`backoff`, `dead`, `released`, `backoff_off`), and a `dead` unit sends one admin alert per
provider and lane per 5 minutes. Kill switch: `DISPATCH_FETCH_ERROR_BACKOFF=0`.

Indeed is claimed through its own direct registry predicate before `LIMIT`, so a LinkedIn/Naukri
backlog cannot hide it. LinkedIn search pages and their required detail requests are separate phone
lanes. A job that needs detail is withheld from ingestion until that durable detail request reaches
a usable terminal result; the old Mongo-wide enrichment sweep is disabled while the dispatcher is
active.

A LinkedIn route is selected before its durable detail row is claimed. A route circuit therefore
pauses the lane without incrementing every job's attempts. After recovery, the detail ledger uses
a durable seven-fresh-to-one-old turn so live work leads while retry debt still drains. The
writer settles a successful detail only after `pipeline.ingest`; an ingestion exception reschedules
that same detail, and replay after a write-before-settle crash is duplicate-safe.

## Continuation lifecycle

The generation contract is used by LinkedIn, Indeed, Naukri, Internshala, Unstop, Cutshort, and
Wellfound through [`registry/scans.py`](../src/registry/scans.py). Workday, Lever, and
SmartRecruiters use the board-specific equivalent in
[`registry/board_scans.py`](../src/registry/board_scans.py), because their terminal generation must
also atomically publish board tiering, ETag, aggregate counts, and the complete listing snapshot.
A successful full page creates exactly one next continuation. A short/empty terminal page closes
the generation. A retryable failure backs off the current unit, but never beyond the generation's
useful deadline. Expired work closes as incomplete with its reason preserved. Only a complete
generation advances the root coverage watermark or board snapshot; the next JobSpy generation
widens its search window back to that watermark (bounded at 14 days), so a transient gap is
actually recovered. Legacy independently scheduled deep-page rows are retired once during
dispatcher startup.

Wellfound has two dispatcher lanes over the same route: five-weight broad India work and one-weight
official-role residual work. Its page-count range grows immediately but requires two complete,
matching generations before it shrinks. Fetch-only mode completes the same durable work while
skipping pipeline ingestion, which is the production-host transport gate before shadow ingestion.

Catalog reconciliation cannot silently overfill these lanes. A candidate provider manifest is
evaluated together with every already-active provider against the direct, phone and Wellfound
request envelopes before it becomes active. Rejection leaves the last-known-good manifest and its
schedules unchanged. Delivery-disabled residual/control targets also keep their configured floor
tier regardless of fresh yield; promotion is an explicit repeated-evidence catalog decision, not a
runtime side effect.

## Compatibility boundary

`DISPATCHER_ENABLED=0` preserves the older tick-based adapters for manual diagnosis and rollback.
Their batch constants remain in configuration for that reason. Production with the dispatcher on
does not use private ATS/Workday/JobSpy executors, positive recurring jitter, a whole-JobSpy
wall-clock guard, or an inline second-phone retry.

The rollback delivery query now enforces the same evidence safety: `detail_status=pending` never
becomes deliverable merely because 20 minutes elapsed. The compatibility enrichment sweep may
repair it; otherwise the ordinary freshness boundary expires it without delivery.
