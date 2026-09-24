# Delivery & the feed↔bot contract

> **Accepted matching contract (2026-09-05, not implemented):** the bot will deliver every fresh,
> relevant, applicable, deduplicated job—no cap, top-K, percentile quota, diminishing threshold, or
> digest suppression. The feed must provide trustworthy semantic and field provenance; a missing
> embedding must not silently become rules-only cross-domain delivery. See
> [multi-domain-source-expansion-plan](multi-domain-source-expansion-plan.md) and the bot's
> [personalization plan](../../bot/docs/personalization-implementation-plan.md).

Delivery has two triggers behind one durable contract. The non-blocking immediate pusher
([`src/delivery/pusher.py`](../src/delivery/pusher.py)) is a latency optimization for rows whose
database write just proved delivery permission. The paced sweep
([`src/delivery/worker.py`](../src/delivery/worker.py)) is the durability authority and recovers
anything the in-memory handoff loses. Adapters never post directly, and neither trigger may send a
row that is absent from Mongo.

Gated by `DELIVERY_ENABLED` (default OFF). Scheduled every 15 minutes.

---

## How the durable sweep works (`deliver_pending`)

1. **Query** processed, undelivered jobs whose persisted `deliverable_until` has not passed, whose
   `job-location/v1` verdict is India-eligible, and whose source identity is resolved. Legacy rows
   temporarily use the old 24-hour `published_time` fallback. A `delivery_episode_state=pending`
   transition is also excluded until its durable episode election finishes. A legacy
   `quality_tier != "low_signal"`
   clause remains but only filters *legacy* docs — the pipeline no longer produces
   `low_signal` (ghost retired).
2. **Materialize the batch first** (`list(...)`), oldest-fresh-first (`sort published_time
   +1`), capped at `DELIVERY_MAX_PER_RUN` (200). It materializes before flipping `delivered`
   because iterating a live cursor over the same field it filters on can skip/re-yield docs,
   and the per-job pace sleep would risk a server-side cursor timeout.
3. **Post each job** once via `BotClient.post_job_alert`. On success, flip `delivered=True`
   **only for the job ids the bot accepted** (see the response contract below — a job the bot
   rejected inside a 200 batch keeps `delivered:false` and is re-sent by the next tick) and
   record delivery latency (published→delivered). One wedged post is caught and counted
   `failed` — it never aborts the rest of the batch.
4. **Pace** `DELIVERY_PACE_SECONDS` (0.2s) between posts.
5. Log the canonical `delivery_run_complete` event: `considered`, `delivered`, `failed`,
   `oldest_age_min`, `duration_ms`.

**Oldest-fresh-first** deliberately doesn't starve jobs about to age past their source-policy
boundary. **Stale, unknown-date, unknown-location, and unresolved-identity jobs are never
delivered**; their observation/decision state remains available for repair and audit.

### Storage disposition is not delivery permission

[`Database.add_jobs`](../src/database/db.py) reports genuinely inserted rows, stored material
revisions, and durably elected new episodes separately. Only a new insert or elected episode may
use the immediate pusher. A title/location/content edit of the same source listing is stored in
place while preserving `delivered`; it never becomes a second alert. If the ten-day job row is
already gone, a non-upserting revision matches nothing and cannot be handed off.

A same source listing returning after more than 45 days uses a persistent episode ID. The job is
first written with delivery blocked, one observer atomically claims the source transition, and the
job becomes `ready` only after that claim. A crash or failed Mongo write leaves the transition
retryable. The immediate handoff performs one final bounded durable-ID read; any missing row is
blocked and counted as the `push_without_durable_job` invariant violation.

---

### The grace period for a row that still owes its description

`deliver_pending` holds back a job with `detail_status: "pending"` until it is
`DELIVER_DETAIL_GRACE_MINUTES` (20) old. Such a row has an unknown experience, and the bot's
scorer reads unknown as **match-all** — so sending it immediately means a fresher and a ten-year
engineer both receive it, and one of them opens something out of their league.

It is a **grace period, not a gate**. Past the window the job is delivered anyway, unplaced:
slightly worse targeting beats never being sent, and being early is the whole value of the
aggregator tier. The enrichment sweep runs every 4 minutes, so it usually wins the race.

The clause is `$or` over `detail_status != pending`, `first_seen <= grace`, and `first_seen`
missing — the last one because **every other source sets no `detail_status` at all** and must be
unaffected.

## The feed↔bot contract

`BotClient` ([`src/delivery/bot_client.py`](../src/delivery/bot_client.py)) POSTs (via
`curl_cffi`) to:

```
POST {BOT_SERVICE_URL}/api/v1/job-alert
Authorization: Bearer {WORKER_API_KEY}
User-Agent: PigeonFeed-Delivery/1.0
```

`job_payload(doc)` sends the source `id` plus `delivery_identity` (the user-facing duplicate
identity), source-listing/opening/campaign fields, all structured location/freshness facts,
`dedup_key`, `title`, `job_url`, `company`, `location`, `job_type`, `job_types` (the
M1 canonical set, e.g. `["full_time", "internship"]`), `experience_required`, `salary_range`,
`job_summary`, `tech_stack_must_have[]`, `tech_stack_good_to_have[]`, `source`, `quality_tier`,
`staffing_shell` (M4 blocklist mark, never drops), bounded role-evidence text/status/route/hash/
version, discovery provenance, and `published_time`. No local vector is sent. A non-200 or transport error returns `False` (the job
stays undelivered and is retried next tick).

**Batch response contract.** Intake protocol v2 returns explicit identity sets:
`{"intake_protocol": 2, "accepted_ids": [...], "deferred_ids": [...], "failed_ids": [...]}`.
Delivery flips `delivered=True` only for `accepted_ids`. A deferred matcher decision and a provider
failure both remain `delivered:false` and are retried by the durable sweep. A 200 response without
the v2 acknowledgement fails closed; deploy-order mismatch may delay a job but cannot lose it.

`BOT_SERVICE_URL` / `WORKER_API_KEY` have dev and prod variants (`*_DEV` selected under
`DEVELOPMENT_MODE=1`) — see [configuration](./configuration.md). The bot must share the same key.

---

## Where responsibility splits (anti-spam)

Anti-spam is deliberately **split across the two services**:

- **Feed side (this worker):** pushes each fresh, processed job **once**, paced, within the
  freshness window. It does not know or care about individual users.
- **Bot side:** owns **per-user matching** (calibrated role admission, experience, location,
  job type, freshness, and source-trust evidence), ranking, logged exploration, and the
  **per-user delivery exclusion** backed by its `pushed` event ledger — so the same posting is
  not re-sent to a user. It delivers every job that passes; it does not target a count.

The feed **paces at the bot**, not per-user, because the bot owns matching, ordering, Telegram
rate pacing, and deduplication. Neither service owns a target delivery count.

---

## Design decisions & rationale

- **A single pusher.** Two divergent push paths (`notifier/bot_api_client` +
  `job_worker.send_job_alert_to_bot`) were consolidated into one `BotClient` behind one worker.
  Ingestion never pushes anymore — the enrichment worker's `send_job_alert_to_bot` is an
  explicit no-op. One pusher means one place to reason about rate, retries, and freshness.
- **Instant sends, not a digest.** Jobs are pushed as soon as they're fresh and processed, not
  batched into a daily digest — freshness is the product edge (an ATS req can close within
  hours). The bot filters each job on relevance/applicability and delivers every valid match;
  there is no per-user cap.
- **Materialize before mutate.** Flipping `delivered` while iterating the filtering cursor is a
  correctness bug (skipped/re-yielded docs) and a timeout risk under pacing. The batch is
  snapshotted first.
- **Freshness gate lives at delivery, not ingest.** Old jobs are still *stored* (corpus, dedup)
  but never *notified* — so a deep board backfill of months-old jobs can't spam users. The gate
  is a delivery concern, keeping the corpus recall-maximal (see
  [pipeline-and-filtering](./pipeline-and-filtering.md)).
- **Fail-open per job.** A single failing post is logged and counted, never fatal to the batch —
  infra errors must not stall the queue.
