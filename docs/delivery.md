# Delivery & the feed↔bot contract

Delivery is a **separate, paced worker** ([`src/delivery/worker.py`](../src/delivery/worker.py))
that is the **only** component that pushes jobs to the bot. The old in-fetcher push (jobs
posted the moment they were scraped) was removed — ingestion and delivery are now fully
decoupled through `jobs.status`.

Gated by `DELIVERY_ENABLED` (default OFF). Scheduled every 15 minutes.

---

## How it works (`deliver_pending`)

1. **Query** `{status: "processed", delivered != True}` plus a freshness gate against
   `cutoff = now - MAX_DELIVER_AGE_HOURS` (default 24h). A legacy `quality_tier != "low_signal"`
   clause remains but only filters *legacy* docs — the pipeline no longer produces
   `low_signal` (ghost retired).

   **The gate is precision-aware.** A row whose source published only a DATE
   (`published_precision == "day"`) gets a 24h window on top of the cutoff, because rounding a
   posting time to the start of a day can only ever move it BACKWARDS — a job posted at 18:00
   and stamped 00:00 reads eighteen hours older than it is. `exact` and `hour` rows get no
   window, and a legacy document with no `published_precision` matches only the plain cutoff, so
   its behaviour is unchanged. Everything past the window is still dropped: this buys back the
   rounding, not the staleness.

   Measured over 7 days of production before the change: 12.1% of Indeed rows were already past
   the cutoff the moment we wrote them, and 21% of those sat in the 24–48h band where rounding
   is the entire explanation — about **22 real jobs a day**, on the board where applying early
   matters most. Workable and Zoho recover ~8 a fortnight each.

   The widest bound (`published_time >= cutoff - 24h`) is ALSO kept at the top level of the
   filter, redundantly. `$or` branches are planned separately and this query sorts on
   `published_time`, so leaving the only range predicate inside the `$or` would cost the
   `{status, published_time}` index and turn the queue-depth count into a scan.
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

**Oldest-fresh-first** deliberately doesn't starve jobs about to age past the cutoff. **Stale
or unknown-date jobs are never delivered** — the freshness filter excludes them (and
`published_time = None` never satisfies `>= cutoff`); the TTL cleans them up later.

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

`job_payload(doc)` sends: `id` (md5 of the job URL — the bot's job identity everywhere),
`dedup_key`, `title`, `job_url`, `company`, `category`, `location`, `job_type`, `job_types` (the
M1 canonical set, e.g. `["full_time", "internship"]`), `experience_required`, `salary_range`,
`job_summary`, `tech_stack_must_have[]`, `tech_stack_good_to_have[]`, `source`, `quality_tier`,
`staffing_shell` (M4 blocklist mark, never drops), `embedding_b64` (M2 phase-2 signal),
`published_time` (M2 freshness signal). A non-200 or transport error returns `False` (the job
stays undelivered and is retried next tick).

**Batch response contract.** The bot's `/api/v1/job-alert/batch` answers `200` with
`{"accepted", "matched", "enqueued", "failed", "failed_ids": [...]}`. Delivery flips
`delivered=True` only for the ids NOT in `failed_ids` — per-job failures inside a 200 batch are
re-sent by the retry sweep instead of being lost (the old count-only body marked the whole batch
delivered and silently dropped the rejected jobs — audit fix 2026-08-12).

`BOT_SERVICE_URL` / `WORKER_API_KEY` have dev and prod variants (`*_DEV` selected under
`DEVELOPMENT_MODE=1`) — see [configuration](./configuration.md). The bot must share the same key.

---

## Where responsibility splits (anti-spam)

Anti-spam is deliberately **split across the two services**:

- **Feed side (this worker):** pushes each fresh, processed job **once**, paced, within the
  freshness window. It does not know or care about individual users.
- **Bot side:** owns **per-user matching** (category / experience / location / quality bar /
  the M1 one-way job-type gate), the M6 relevance model (per-user taste multipliers, honest
  labels, logged exploration), and the **per-user delivery exclusion** backed by its `pushed`
  event ledger — so the same role isn't re-sent to a user (the old fingerprint collection and
  the hourly/daily caps were removed 2026-08-12).

The feed **paces at the bot**, not per-user, because the bot owns the per-user volume decision.

---

## Design decisions & rationale

- **A single pusher.** Two divergent push paths (`notifier/bot_api_client` +
  `job_worker.send_job_alert_to_bot`) were consolidated into one `BotClient` behind one worker.
  Ingestion never pushes anymore — the enrichment worker's `send_job_alert_to_bot` is an
  explicit no-op. One pusher means one place to reason about rate, retries, and freshness.
- **Instant sends, not a digest.** Jobs are pushed as soon as they're fresh and processed, not
  batched into a daily digest — freshness is the product edge (an ATS req can close within
  hours). The bot's per-user cap prevents the firehose from becoming spam.
- **Materialize before mutate.** Flipping `delivered` while iterating the filtering cursor is a
  correctness bug (skipped/re-yielded docs) and a timeout risk under pacing. The batch is
  snapshotted first.
- **Freshness gate lives at delivery, not ingest.** Old jobs are still *stored* (corpus, dedup)
  but never *notified* — so a deep board backfill of months-old jobs can't spam users. The gate
  is a delivery concern, keeping the corpus recall-maximal (see
  [pipeline-and-filtering](./pipeline-and-filtering.md)).
- **Fail-open per job.** A single failing post is logged and counted, never fatal to the batch —
  infra errors must not stall the queue.
