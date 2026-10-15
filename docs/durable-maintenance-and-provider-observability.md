# Durable maintenance and provider-first observability

Maintenance and source health now use the same rule as acquisition: process memory is execution,
SQLite is current truth. A deploy can delay work briefly, but it cannot reset a due-time, repeat a
recent success, or make one provider disappear behind a healthy parent adapter.

## Anchored maintenance

[`src/registry/maintenance.py`](../src/registry/maintenance.py) stores one bounded row per task in
`maintenance_tasks`. The manifest is assembled in [`src/maintenance.py`](../src/maintenance.py).
Known tasks are the bounded terminal-work purge, exact registry snapshot, local catalog reconciliation, weekly Cutshort and
Wellfound remote-catalog refreshes, board reconciliation, stuck-job janitor, seen-cache prune, and
capacity check (only when their owning feature is configured).

On first migration a task starts due. A claim atomically checks the durable boundary and acquires a
short owner/token lease. Completion is fenced by that token. A crash leaves the same boundary due;
another process may reclaim it only after lease expiry.

Success advances from the previous scheduled boundary:

```text
next = previous_due + interval
while next <= successful_completion:
    next += interval
```

This coalesces missed periods without cadence drift. Failure never advances the cadence or last
success. It records a typed outcome and bounded retry time. Removed tasks become disabled rather
than remaining executable through stale metadata.

Boot performs only local last-known-good catalog reconciliation and the first exact snapshot after
registry migration and before the dispatcher starts. It never waits for a remote provider taxonomy.
Remote Cutshort and Wellfound refreshes are durable weekly maintenance units; every catalog HTTP
request uses the same direct-host, dispatcher-direct, global-start and decoded-byte gates as normal
work. Prometheus is process-local, so a restart also republishes the exact snapshot when its durable
five-minute boundary is not yet due; that read-only boot publication does not move the durable schedule.
All overdue work is serviced one at a time through the shared `maintenance_lane` APScheduler entry
every 30 seconds. The scheduler tick is only a pump: losing it does not lose the durable due state.

**Which task runs next.** One tick runs one task, and a tick that falls inside a running task is
skipped. The task is picked by priority (the lowest number first), then by due time. One rule
comes before that: a task that has been due for 10 minutes (`_STARVED_AFTER_SECONDS`) goes first,
the one that has waited longest first. Without that rule a slow, frequent, high-priority task can
take every tick. It happened in production from 2026-10-08: `registry_snapshot` (priority 0, due
every 60 seconds, 40 to 50 seconds per run) ran every minute, and the archive upload, the
listing-memory purge and the daily backup stopped. Whether it happened depended only on the
second at which the process started.

## Exact provider/work-lane snapshot

[`src/registry/snapshot.py`](../src/registry/snapshot.py) performs one serialized, grouped SQLite
read approximately every five minutes. It covers:

- each ATS vendor and Workday listing lane;
- Indeed, LinkedIn and Naukri discovery;
- Internshala, Unstop and Cutshort discovery;
- Wellfound broad and official-role scans;
- mandatory ATS/Workday/LinkedIn details;
- scan generations and page continuations; and
- every maintenance task.

The snapshot distinguishes `runnable`, `leased`, `retry_wait`, `not_due`, and `terminal`. Oldest due
age is calculated from `next_poll_at`/`next_attempt_at`, so a never-polled target is truthfully late.
Detail rows use the ledger's own `detail_work.TERMINAL` set for both the state and the oldest-due
filter. A hand-copied list once missed `complete_with_experience`, `complete_checked_unstated` and
`posting_gone`, so finished rows counted as runnable and their old retry time became the oldest
due age. The scan-work classifier likewise includes `dead`; omitting it made expired scan pages
look like an old live backlog. `feed_queue_oldest_due_age_seconds` is one gauge per lane; the soak monitor reports the
largest lane value (the worst lane), never a sum across lanes.
The full value set is built before metrics are changed. If the read fails, the previous complete
snapshot stays exposed and `feed_registry_snapshot_completed_timestamp_seconds` ages. Successful
replacement clears vanished bounded label children, preventing a target from appearing in both its
old and new tier/status.

Primary metric families are:

- `feed_provider_enabled{provider,lane}` — explicit 1/0, including disabled Wellfound;
- `feed_queue_units{provider,lane,state}` — exact current durable work;
- `feed_queue_oldest_due_age_seconds{provider,lane}`;
- `feed_queue_last_good_service_timestamp_seconds{provider,lane}`;
- `feed_work_units_total{provider,lane,outcome}` — typed execution outcomes;
- `feed_maintenance_*` — due age, last success, failure streak, outcomes and duration; and
- `feed_registry_snapshot_*` — snapshot time and cost.

Labels are implementation-owned bounded enums. Board IDs, tenants, queries, URLs, jobs, cursors,
generation IDs and exception messages remain forbidden as metric labels.

The dispatcher work tables are not an event archive. Finished scan and board-scan generations are
kept for two days for debugging. Every six hours, `registry_work_purge` removes at most 20,000
rows in separately committed batches of 500, stopping after five seconds even if the row cap was
not reached. It deletes terminal children only under a terminal parent, then parents with no
children. The terminal-age indexes make the drained steady-state pass four cheap no-op deletes;
the completion log records counts, duration and whether a cap stopped the run. `detail_work`
remains intact because it prevents repeat detail fetches.

## Failure semantics

A request returning zero jobs is `empty_success`: the provider was served. Due phone work with no
healthy phone is `no_attempt`; it cannot refresh good-service time or create a healthy provider
signal. Fetch and ingest failures remain attached to the provider/work lane even when a sibling in
the same adapter succeeds.

Phone circuit state is durable. `feed_phone_health_state{phone,state}` exposes the bounded
`closed|open|half_open` enum as a one-hot gauge. Candidate reads do not reserve probes; one selected
request owns a two-minute recovery lease. If no phone is confirmed healthy for 30 minutes the feed
sends one admin alert, followed by one recovery alert after a successful phone response.

The generated Pigeon Engine dashboard begins with a provider-first operational row. Legacy
source-run and registry panels remain as compatibility views, but they are no longer the primary
health boundary.

## Recommended Grafana alerts

These are slow cross-run conditions; app alerts continue to own immediate context-rich circuit and
credential failures.

```promql
# snapshot missing for more than two intended intervals plus scheduler tolerance
time() - feed_registry_snapshot_completed_timestamp_seconds > 720

# a route is enabled, has runnable debt, and lateness is increasing
feed_provider_enabled == 1
and on(provider,lane) sum by(provider,lane)(feed_queue_units{state="runnable"}) > 0
and on(provider,lane) feed_queue_oldest_due_age_seconds > 3600

# maintenance has stayed overdue beyond the ordinary short retry window
feed_maintenance_overdue_age_seconds > 3600

# phone work repeatedly had no route
sum by(provider,lane)(increase(feed_work_units_total{outcome="no_attempt"}[15m])) > 0
```

Provider-specific service-gap thresholds should be set from the accepted lane cadence; raw backlog
count alone is not an alert because a large young queue can be healthy while one permanently stuck
unit can be severe.
