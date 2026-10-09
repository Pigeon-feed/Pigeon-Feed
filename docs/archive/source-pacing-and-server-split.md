# Source pacing, and splitting the browser sources onto a second server

> **Archived on 2026-10-09. History only.** This page does not describe the feed as it runs today. Current scheduling: [continuous-source-dispatcher](../continuous-source-dispatcher.md). The second server was not built. Unfinished work is tracked in [pending-work-and-risks](../pending-work-and-risks.md).

> **Historical pacing record:** the tick/batch architecture in Part 1 was replaced on
> 2026-09-20. The production-intended runtime is now the
> [continuous source dispatcher](../continuous-source-dispatcher.md): durable one-page/detail work,
> one shared request pool, fixed persisted route contracts, and one writer. The measurements below
> explain why bursts were removed, but its tick tables and adaptive-capacity language are no longer
> operational configuration. The server-split discussion remains background only.

Two related things. First, the historical pacing design and why it changed. Second, the plan for
moving isolated sources to a second OCI box when they are ready.

---

## Part 1 — Pacing: small tick, bounded batch, staggered start

Every source has the same shape:

> a **small tick** that drains a **bounded batch** from a **durable queue**.

| Source | Tick | Batch | Capacity/day | Queue |
|---|---|---|---|---|
| ats | 2 min | 80 boards | 57,600 | `ats_boards` (SQLite) |
| niche | 2 min | 8 pages | 5,760 | `listing_targets` (SQLite) |
| workday | 10 min | 8 boards | 1,152 | `workday_boards` (SQLite) |
| jobspy | 2 min | 20 free + 34 proxied targets | — | `listing_targets` (SQLite) |
| wellfound | 180 min | whole run | — | none yet |

Naukri left this table 2026-08-08. It is no longer its own source: it runs inside the `jobspy`
row above, which is also why the second server is no longer needed for it.

Each source also has an `offset_seconds` so two ticks never fire on the same second, plus ±5%
jitter so they do not drift back together.

### Why it changed

The server showed a CPU spike to 60–75% every 15–20 minutes, with high hypervisor **steal**
time (52% at the worst spike). The cause was not the amount of work. It was the shape.

**The board registry already spread the work.** Every board has its own `next_poll_at` with
jitter, so boards become due at different moments. That part was fine.

**The tick threw the spreading away.** ATS ran every 30 minutes. `get_due_boards` collected
*every* board that had become due during those 30 minutes and handed all of them to a
32-thread pool at once. A 30-minute spread became a 30-second burst. Workday did the same on
its own offset, and two 30-minute jobs offset from each other produce a spike about every 15
minutes.

**And the queue was permanently oversubscribed.** `bootstrap_from_mongo` inserts every board on
the `new` tier, and `POLL_NEW_H` is 3 hours. So:

```
demand    37,863 boards ÷ 3h   = ~12,600 board-fetches per hour
capacity  800 per run × 2 runs = ~1,600 per hour
```

The queue wanted about **8×** what the tick could deliver. `get_due_boards` therefore never
returned a partial batch. Every single tick took the full 800. It did not occasionally spike —
it spiked at maximum, twice an hour, by construction.

On a burstable OCI shape this is doubly bad: exceeding the baseline CPU allocation is answered
with steal time, so bursting also gets *less* work done.

### What the fix is not

It is not a throughput cut. 800 boards per 30 minutes and 80 per 2 minutes are the same rate.
Only the peak changes:

| | Before | After |
|---|---|---|
| Boards per burst | 800 | 80 |
| Peak concurrent requests (ats + workday) | 56 | 12 |
| ATS capacity | 38,400/day | 57,600/day |
| Headroom over 37,863 boards | 1.4% | 52% |

The old capacity was the part nobody noticed. A full sweep of 37,863 boards took 23.7 hours
against a 24-hour floor. The floor was being met with 1.4% to spare, and would have broken
silently as the catalog grew.

### Paced work holds a scheduler slot without using it

The blocking pool is **5 workers** (raised from 3 on 2026-08-08). The extra slots are not for
more work — they are waiting room.

A LinkedIn tick holds a slot for up to 90s of its 120s interval and the detail-enrich sweep for
~64s of its 240s, both spending over 90% of that asleep between paced requests, because the
interval they respect is **LinkedIn's rate limit, not this box's capacity**. Measured duty cycle
across every scheduled job is ~150% of one slot: fine on average, and not at the peak, where
those two overlap and leave a single slot for ats, niche and the embed sweep.

A sleeping thread costs a stack. Concurrent WORK is what would hurt a 1 GiB box, and that stays
bounded elsewhere — each source's own fetch pool (ATS 8, Workday 4), the per-phone proxy pacer,
and the per-tick batches.

### Sizing rule

```
capacity/day = (60 / tick_minutes) × batch × 24
demand/day   = active_boards / average_poll_interval_days
```

**Raise the batch, not the tick.** A longer tick with a bigger batch has identical throughput
and brings the burst straight back.

### Seeing a backlog

`get_due_boards` caps its result at the batch, so from the caller's side "exactly enough work"
and "eight times too much work" look identical. That is why the oversubscription went unseen.

Every board tick now logs `board_tick_backlog`:

```json
{"event": "board_tick_backlog", "kind": "ats", "due_total": 5000,
 "batch": 80, "taken": 80, "backlog": 4920, "status": "behind"}
```

`status: behind` logs at WARNING. If it stays behind, raise `ATS_MAX_BOARDS_PER_RUN`.

Under the continuous dispatcher each unit is one claimed board, so `batch` is the number of boards
the unit claimed (normally 1), not `ATS_MAX_BOARDS_PER_RUN`. `due_total` counts only due boards
that are not leased, because a leased board is already being worked. With one board per unit the
queue is `behind` whenever more than one board is due, so the WARNING is rate-limited to one per
minute per kind; repeats inside that minute log at DEBUG and the next WARNING carries
`suppressed_since_last_warning`.

A backlog is not always wrong. While the registry warms up, every board sits on the 3-hour
`new` tier and the queue is *meant* to be behind — boards drain oldest-first and settle into
`dormant` (7 days) after `POLL_PROBATION_CHECKS` empty India checks. Expect `behind` for the
first few days after a re-seed, then `keeping_up`.

### The values live in the environment, not just the code

`ATS_MAX_BOARDS_PER_RUN`, `WORKDAY_MAX_BOARDS_PER_RUN`, `ATS_FETCH_WORKERS` and
`WORKDAY_FETCH_WORKERS` are all set explicitly in `.env` and in the OCI Vault bundle. **Changing
the defaults in `src/config.py` does nothing on its own** — the environment value wins. Any
deploy of this change has to update the Vault bundle too, or production keeps the old
800/32 pacing and keeps spiking.

---

## Part 2 — Moving the browser sources to a second server

Not done yet. This is the plan for when Naukri and Wellfound are hardened.

### Split

| | Server 1 (current) | Server 2 (spare) |
|---|---|---|
| Sources | ats, workday, niche, jobspy | naukri, wellfound |
| Delivery | **yes** | no |
| Embedding sweep | yes | no |
| Mongo | shared | shared |
| SQLite registry | its own | its own |

### Why the browser moves and the rest stays

1. **Memory.** The box has 2.3 GiB total, with ~390 MiB of application memory and most of the
   rest in reclaimable page cache. A Chromium instance plus xvfb is 300–500 MiB on its own, and
   browser memory grows with each page. An OOM kills the container and takes ATS with it — the
   source producing nearly all 18,660 jobs.
2. **Kind of CPU.** Every other source is I/O-bound: send a request, wait. Page rendering is
   sustained CPU. The shape is burstable and already shows steal under load, so sustained CPU
   gets throttled hard.
3. **Blast radius.** A browser crash or memory leak should not stop ATS.

JobSpy stays on server 1 for now. It is Python and HTTP, so its cost profile is like niche, not
like a browser. Move it later if it proves heavy — that is a flag change, not a code change.

### The split needs no code

Every source is gated by its own `*_ENABLED` flag, and the single pusher by `DELIVERY_ENABLED`.
So server 2 is a config difference only:

Naukri no longer needs server 2 at all -- it stopped being a browser source 2026-08-08 and now
runs in the JobSpy tier on server 1. Wellfound is the only remaining reason for the split.

```bash
# server 2
WELLFOUND_ENABLED=1
ATS_INGESTER_ENABLED=0
WORKDAY_ENABLED=0
NICHE_ENABLED=0
JOBSPY_ENABLED=0
DELIVERY_ENABLED=0        # server 1 is the only pusher
MONGO_URI=<same as server 1>
```

**The one rule: the source sets must be disjoint.** If both servers enable the same source they
both fetch it, and the work is duplicated.

### What already works across two servers

- **Cross-server dedup.** `dedup_and_ledger` uses the shared `seen_jobs` collection in Mongo, so
  a job found on server 2 still collapses against the same role found on server 1.
- **Delivery.** The delivery worker polls Mongo for `processed` + `delivered: false`. It does not
  care which server wrote the job, so server 1 delivers server 2's jobs with no wiring.
- **Per-server queues.** `listing_targets`, `seen_listings` and the board tables are local SQLite.
  Each server owning its own is correct, because the source sets do not overlap.

### Open items (deployment work, not application work)

These are the reasons this is a separate piece of work:

1. **Log shipping.** Server 1 runs Grafana Alloy. Server 2 needs its own Alloy config pointing at
   the same Grafana Cloud endpoint, with a distinct `nodename` label so the two are separable.
   Copy `config.alloy` and change the instance label.
2. **CD pipeline.** The current workflow deploys to one host. It needs either a second job or a
   host matrix, with a separate secret set for server 2.
3. **Secrets.** Server 2 needs its own OCI Vault bundle, or read access to the same one. It needs
   the Mongo URI, and does *not* need `WORKER_API_KEY` or `BOT_SERVICE_URL` if delivery is off.
4. **Volume.** Server 2 needs its own `registry_data` volume for its SQLite queue, same as
   server 1.
5. **Metrics port.** Both expose `/metrics` on 9109. Grafana needs to scrape both with distinct
   labels, or the two series merge.

### Freshness targets this is meant to protect

| Tier | Target |
|---|---|
| Aggregators (LinkedIn, Naukri, Unstop, Internshala) | most jobs within 1–2h, some within 3–5h |
| ATS boards | hard floor 24h; stale boards may go dormant at 7 days |

Splitting exists to protect these. A browser OOM on a shared box costs the ATS floor, and that
is a much bigger loss than delaying the browser sources.
