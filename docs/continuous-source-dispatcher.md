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
the counter spans every subrequest in a work unit. Ashby's streaming board visit reserves the
whole shared byte budget and cannot overlap another decoded response. Lever's adaptive pages and
Ashby streaming remain the source-specific protection for unusually large boards.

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

A unit refused by a rate or resource gate remains attached to its lane until the exact next-ready
time; it is not released and reclaimed in a polling loop. Other runnable lanes are inspected in the
same dispatcher cycle. Never-served lanes use their first-ready time for the service-gap guarantee,
so startup traffic cannot starve a newly introduced low-weight lane. The single processor measures
its CPU time and sleeps as required to stay within `DISPATCH_PROCESSOR_CPU_DUTY` (10% by default).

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
