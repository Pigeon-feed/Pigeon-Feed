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
  -> service-gap floor, then weighted fair queueing (WFQ) lane selection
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
| Wellfound | 1 in flight; one start per 30 seconds; broad/role weights 5:5 (server IP; with `WELLFOUND_ROUTE=phone` the same pace per phone, see below) |

### Wellfound role-lane capacity (resolved 2026-09-27)

The 30-second Wellfound start gap is a fixed safety envelope (DataDome-protected site; no
production transport soak has been run yet), so it was not changed. Its capacity numbers:

- 120 Wellfound page starts per hour in total, shared by the broad and role lanes;
- under the old deadline-first selector the weights were only a tie-break, and the role lane lived
  on its 150-second service gap (about 24/hour); even under WFQ, 5:1 weights would give it about
  20/hour whenever broad also had work;
- 515 official role roots on the 24-hour cadence need about 21.5 page-one starts per hour, before
  any continuation pages;
- after the release-soak cold start, 508 role pages were pending. With about 0-2.5 spare starts
  per hour, that queue cannot drain while the broad lane is busy.

Resolution: the WFQ selector makes weights real, and broad and role now have equal weights (5:5).
When both have work each gets about 60 of the 120 starts per hour, above either lane's ~36/hour
demand; when one is empty the other takes the whole route. Total Wellfound traffic is unchanged.
Shortening the 30-second gap itself still needs production evidence that Wellfound tolerates it.
| each healthy phone | 1 in flight; the configured pace gap (1.6 s), stretched to the phone's latency average |
| each (phone, board) | its own hourly budget: LinkedIn 403.75, Naukri 71.25, Wellfound 120 (see below) |
| phone work classes | dynamic LinkedIn-query/detail reservations plus a protected Naukri share |
| Naukri on each phone | its separate persisted per-route hourly safety cap (300/h) |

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

### Per-board phone budgets (2026-09-28)

Each site blocks on its own rule. Naukri refuses on cumulative volume per IP (trouble above about
1,200/h on one IP). LinkedIn refuses bursts, which the start gap handles. Wellfound is behind
DataDome. Until 2026-09-28 every phone had one 475/h bucket for all boards, so extra traffic to one
site silently took capacity from another. Now (`DISPATCH_PHONE_BUDGET_MODE=per_board`, the
default) the start claim for a phone unit is:

- the **device** (shared by all boards, because it is one physical phone): one request in
  flight, and a start gap of `max(JOBSPY_PROXY_PACE_SECONDS, latency average)`, capped at 30 s;
- the **(phone, board) budget** from `PHONE_BOARD_HOURLY_BUDGET`, at the adaptive rate below. The
  bucket holds at most 5 minutes of the rate, and a rolling-hour ledger makes the rate a hard
  hourly ceiling. Scope `contract` / `phone-budget:{label}:{board}`;
- for LinkedIn and Naukri, the same class contract as before. Its inputs are the LinkedIn and
  Naukri budgets. The defaults (403.75 + 71.25 = 475; 71.25 / 475 = 0.15) give exactly the old
  numbers: 1 phone = 71 Naukri + 404 LinkedIn, 2 phones = 142 + 808, and the same search/detail
  split and 5% search floor;
- for Naukri, the 300/h `PROXY_SITE_HOURLY_CAP` rolling cap, unchanged.

Wellfound on a phone (`WELLFOUND_ROUTE=phone`) takes only the device gap and its own
`phone-budget:{label}:wellfound` (120/h, and at least `WELLFOUND_START_GAP_S` = 30 s between
starts on one phone). It is not part of the LinkedIn/Naukri class split, so it cannot take their
capacity. If no phone is healthy for Wellfound, the claimed page is released and a `no_attempt`
is recorded (60 s throttle), exactly like LinkedIn search; it never falls back to the server IP.
The Wellfound adapter reports each result to the proxy pool with `site="wellfound"`: 403/429 =
`blocked` (cools only Wellfound on that phone), transport failure = `error`, anything else = `ok`.

**Adaptive rate (AIMD).** Inside each budget, [`phone_rates.py`](../src/sources/phone_rates.py)
keeps an in-memory rate per (phone, board), fed by every `ProxyPool.report`:

| Event | Effect on that (phone, board) rate |
|---|---|
| block (429, captcha, 403, Naukri 406) | x 0.5 (`PHONE_RATE_BLOCK_FACTOR`) |
| transport error / timeout | x 0.7 (`PHONE_RATE_ERROR_FACTOR`); every board on the phone if no board was named |
| 10 minutes with no cut, then a success with latency average <= 5 s | + 10% of the budget |
| any | never below 10% of the budget, never above the budget |

The budget is the ceiling measured from each site's limits; the controller only backs off below
it. A Naukri block therefore halves only Naukri on that phone; LinkedIn on the same phone and
Naukri on other phones keep their rates. The latency average (EWMA, alpha 0.3, successful
requests only) is also what stretches the device start gap. Because a phone already runs one
request at a time, the stretched gap matters mainly right after a slow period: the next start
waits for the average instead of following a fast reply at once. State is in memory, like the
pool's health: a restart starts every rate at its budget (the pool's per-board cooldown and the
persisted circuits still hold across a restart).

Kill switches: `DISPATCH_PHONE_BUDGET_MODE=shared` restores the old claims exactly (one 475/h
device bucket, class split, Naukri cap; in that mode a Wellfound phone unit also spends the
shared device total but keeps its own 120/h cap). `PHONE_RATE_ADAPTIVE=0` keeps per-board budgets
but runs every pair at its full budget with the configured gap.

Metrics: `feed_phone_capacity_allocation_per_hour{kind}` adds `linkedin_budget`,
`naukri_budget`, `wellfound_budget` (per-phone budget x healthy phones) next to the dynamic
`linkedin_query` / `linkedin_detail` / `naukri` split; `feed_phone_board_budget_per_hour{board}`,
`feed_phone_board_rate_per_hour{phone,board}` (current adaptive rate) and
`feed_phone_latency_ewma_seconds{phone}`. `feed_phone_starts_total{kind="wellfound"}` counts
Wellfound phone starts.

## Fairness and schedule truth

[`registry/scans.py`](../src/registry/scans.py) turns every recurring aggregator target into a scan
generation. Page one is the only recurring root. Page two and later are continuation work owned by
that generation, not independently scheduled targets. One root cannot overlap itself, and a
restart resumes the outstanding continuation.

The selector (`DISPATCH_SELECTOR=wfq`, since 2026-09-27) combines:

1. a maximum service gap per lane (the floor), checked first, so a large queue cannot starve a
   smaller provider;
2. weighted fair queueing: the ready lane with the smallest virtual finish wins; each start adds
   `1 / weight` to its lane. A lane that was empty re-joins at the current system virtual time, so
   idle time is not saved up for a burst; only fair-share picks move system virtual time;
3. an optional expiry override (`DISPATCH_URGENT_EXPIRY_S`, default 0 = off): scan or board-page
   work expiring within the window may win, at most on every other pick.

Why not the due/deadline time: board and detail units carry a past due time while scan and
continuation units carry a future expiry, so deadline-first gave every pick to boards and pinned
every scan lane at its floor (soak: Naukri exactly 120/h, Wellfound role 24/h). Intended shares
when every lane has work and its route allows a start (weights): ATS 6, LinkedIn detail 5,
Wellfound broad 5, Wellfound role 5, LinkedIn search 4, ATS detail 3, Workday 2, Workday detail 2,
Internshala 2, Indeed 2, Naukri 2, Unstop 1, Cutshort 1. Route envelopes still cap each lane
(Wellfound 120/h, each phone's per-board budgets, Naukri's protected share), so a weight never raises traffic
to a site. `DISPATCH_SELECTOR=deadline` restores the old rule and cost exactly.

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


Manifest admission (`validate_manifest_capacity`) still checks route and phone budgets only. A
per-lane check was considered and not built: under WFQ a lane's capacity is its weighted share of
whatever the other lanes leave, not its service-gap floor, so a static check would compare against
the wrong number (and its conservative page forecasts, for example 5 pages per Wellfound role root
against ~1.7 measured, would raise false warnings). Runtime starvation is visible instead in
`feed_dispatch_picks_total{reason="floor"}`: a lane picked mostly by its floor is starved.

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

Wellfound has two dispatcher lanes over the same route, with equal weights: broad India work and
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
