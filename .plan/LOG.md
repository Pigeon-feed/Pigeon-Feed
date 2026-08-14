# Running log

> **TEMPORARY FILE - DELETE BEFORE PUSHING TO GITHUB.**
> Durable conclusions must be folded into `docs/` first.

---

## 2026-08-09 - Delivery research (read-only, no code changed)

Scope: answer the founder's two questions before any implementation.
Rule set for this phase: **prod is READ-ONLY** (understanding only); all changes go to dev.

### Q1. Is delivery immediate? No. It is a 15-minute poll.

Traced the whole path in code.

| Stage | Where | Cadence / cost |
|---|---|---|
| source tick -> fetch -> `pipeline.ingest` -> Mongo | `orchestrator.run_source` | ats/niche/jobspy 2 min, workday 10 min |
| job written `status=processed, delivered=false, embedding_status=pending` | `pipeline.ingest` (`src/pipeline/pipeline.py:70`) | inline, no push |
| embedding written | `run_embed_sweep`, `main.py:327` | every 3 min, jitter 20s |
| detail (description/experience) second chance | `run_detail_enrich_sweep`, `main.py:334` | every 4 min |
| **delivery poll** | `run_delivery`, `main.py:341` | **every 15 min, no jitter, no misfire grace** |
| batch shape | `deliver_pending`, `src/delivery/worker.py:54` | `limit(200)`, sort `published_time` ASC, `time.sleep(0.2)` per job |
| detail grace | `worker.py:47` | a job owing a description is held up to **20 min** |
| POST | `BotClient.post_job_alert` | one HTTP call per job, 15s timeout, synchronous |
| bot fan-out | `JobBroadcaster.broadcast_job_alert` | `asyncio.gather` over all matched users, **no rate limiter** |

`pipeline.ingest` already has the written docs in hand (`survivors`, line ~158) and returns
only counts. Nothing calls delivery from the ingest path.

**Measured (dev, the only cluster with `delivered_at`):**
- steady state, excluding the one backlog-flush minute: n=38, p50 **0.8 min**, p90 **957 min**, max 2741 min
- gaps between delivery-active minutes: 909, 1229, 353, 63, 480, 448 minutes - delivery is not
  running on its 15-min tick in dev at all
- one flush of **200 jobs in a single minute** (2026-08-09 03:45) = `max_deliver` saturated
- 54.5% of dev jobs (2,893/5,304) and **83.7% of prod jobs (10,388/12,414)** were already older
  than the 24h window at the moment they were written. Latency is not why those are lost.

**Prod feed build is older**: `delivered_at` is present on 0 of 12,589 prod jobs but on 238 dev
jobs. Prod cannot be measured for our own latency at all.

### Q2. Telegram rate limit - it has never been hit

3,262 real `pushed` events on prod:
- **min gap between two messages to the same chat: 1.11s.** Zero gaps below 1s.
- max fan-out for one job: **15 users**. Global peak: **15 msg/sec** (limit ~30).
- per-user-per-hour: max exactly **8**, hit 27 times, never exceeded.
- per-user-per-day: **79 user-days sit at exactly 20** (= the `moderate` daily cap), one at 40.

The pacing is accidental. The feed posts serially at 0.2s and the bot does ~19 blocking Mongo
round trips per alert on the event loop, so the bot physically cannot exceed ~1 msg/sec to one
chat. Fixing B28 (async Mongo) removes that accidental limiter.

**The binding constraint today is the daily cap of 20, not the rate limit and not the hourly 8.**
25 of 28 active users have `alert_intensity` unset, which resolves to the `"moderate"` key = 20.

### N2 cause isolated: it is the USER vectors, not the job vectors

- job embeddings: **12,589/12,589 prod and 5,358/5,358 dev present**, `embedding_status=done`.
- **25 of 28 active prod users have no `interest_vector` at all.**
- only 1 active prod user has an `ideal_role`.
- `rebuild_user_vector` is called from exactly two places: `handlers/finish.py:60` (Confirm tap)
  and `handlers/commands.py:61` (free-text reply). Both are later additions. Nothing backfills.

Consequence: for 89% of active users `semantic_score` returns `None`, weights renormalize to
exp 58% / loc 42% (`soft_scorer.match_score:150`), and since no location value can be rejected
(N1), the score is effectively experience-only.

The 3 users who DO have a vector are 1538-byte BinData - the same size a stale MiniLM vector
would be, because MiniLM is also 384-dim. Size cannot tell them apart. They are probably
pre-switch vectors and need the re-embed tool.

### Memory measurements (bot venv, Python 3.14.3, 10k users)

| Option | Cost |
|---|---|
| `dict[int, float]` (rate limiter / next_send_at) | **0.81 MB**, 85 bytes/user |
| outbox of JOB IDS, 50 bursting users x 100 pending | **0.26 MB** |
| outbox of RENDERED MESSAGES, same shape | **10.02 MB** |
| one parked `asyncio.Task` per user | **12.84 MB**, 1,346 bytes/user |

Conclusion: a rate limiter is not a queue. Storing ids instead of rendered HTML is 38x cheaper.
One task per user costs 16x the flag and is lost on restart.

### Burst logic as it actually exists

`_BURST_SILENCE_SECONDS = 8.0` in `broadcaster.py:55`, backed by `self._last_send_time`, an
in-memory dict on the `JobBroadcaster` instance. It is **8 seconds, not 5 minutes**, and it is
lost on every Render restart. The founder's R4 asks for 3 minutes; R5 asks for this to go.

---

## 2026-08-11 - Delivery plan settled (PART 9 of IMPLEMENTATION-PLAN.md)

Read-only measurement on prod; no prod writes at any point.

### Measurements that decided the design

**Matching is the bottleneck, not delivery.** The real scorer, one verified core, BLAS pinned to
1 thread, 901 jobs:

| users | pairs | pure-Python `_cosine` | one matrix multiply | speedup |
|---|---|---|---|---|
| 28 | 25,228 | 0.8 s | 0.4 ms | 2,185x |
| 250 | 225,250 | 6.7 s | 2.0 ms | 3,255x |
| 1,000 | 901,000 | **27.5 s** | 10.6 ms | 2,588x |
| 5,000 | 4,505,000 | **134 s** | 55.0 ms | 2,441x |

At 1,000 users a single burst freezes the whole bot for 27 seconds, `/health` included, because
`_cosine` is a pure-Python loop over 384 floats run on the event loop.

**A measurement I had to throw away.** The first run let OpenBLAS spawn one thread per core onto
a single pinned core: 1150x at 28 users, 6x at 250 -- impossible as a trend. Re-run with
`OMP_NUM_THREADS=1` set before importing numpy. This is also a production setting (9.3.5).

**Fingerprint cost, from 5,015 real prod documents: 181 bytes each** including indexes.

| | 45 days (today) | 48 hours (agreed) |
|---|---|---|
| 1,000 users x 50/day | 389 MB | **18 MB** |
| 10,000 users x 50/day | 3.9 GB | 181 MB |

At 1,000 users the current TTL would fill **76% of a 512 MB M0** with fingerprints alone.
(Ignore the dev figure of 1,995 bytes/doc -- 78 documents in minimum-sized extents.)

**User-vector matrix at 10,000 users: 14.6 MB.** Cheap enough to keep resident.

### A live conflict found while reasoning about the TTL

The feed's ledger deliberately re-delivers a `dedup_key` last seen **more than 21 days** ago as a
new hiring cycle. The bot's fingerprint TTL is **45 days**. So between day 21 and day 45 the feed
decides to send and **the bot silently drops it** for that user. Two components disagree and the
bot wins by accident. Cutting the TTL to 48 h fixes this as a side effect. Not yet measured for
frequency -- it is a logic conflict, confirmable against `seen_jobs` + `delivered_fingerprints`
if wanted before acting.

### Decisions

| Question | Decision | Reasoning |
|---|---|---|
| Feed -> bot transport | **One POST per tick carrying the whole batch**, replacing one POST per job | not the HTTP cost -- the bot does ~19 Mongo round trips *per job*, so 901 jobs is ~17,000 round trips |
| Payload | **Include the embedding**, plus `source` and `quality_tier` | the bot re-fetches every job from Mongo purely to read its vector |
| Push vs poll | **Push**, with the 15-min poll demoted to a retry sweep | the feed already knows when jobs are ready; polling is guessing |
| Pending work | **Continuous in-memory outbox of job IDs** | job IDs are 38x cheaper than rendered HTML (0.26 MB vs 10.02 MB for 50 users x 100 pending) |
| Bounded window (20/user) | **REJECTED** by the founder, and correctly | only earns its keep above a few thousand users. Revisit when bot memory on Render actually grows |
| Cursor model | **REJECTED** | forces strictly time-ordered sending, which costs best-first ranking |
| Durability | **48-hour fingerprints** rebuild the outbox after a restart | no new collection; both backstops already exist |
| Rate limiting | **Proactive token buckets**: 1/sec per chat, ~28/sec global | founder's explicit call: `Retry-After` is the seatbelt, not the steering. Do not run far under the limit either |

### Framing that made the storage question tractable

This is the timeline fan-out problem. **Fan-out on write** (a row per user per job) grows as
users x jobs -- that is the Mongo queue collection the founder rejected, for the textbook reason.
**Fan-out on read** stores the job once and computes each user's list on demand. It needs three
things and all three already exist: fresh jobs (indexed), which of them match (one matrix
multiply), minus what the user already got (fingerprints).

### Open, deliberately

- **`dedup_key` includes location**, so the same role in two cities is two keys and two
  deliveries. The founder's Accenture case. Fingerprints never protected against this at any TTL.
  Deferred to a later iteration by explicit decision.
- **The sustained-rate case.** If a user's match rate exceeds 1 job/sec sustained, the outbox
  grows without bound. Not solvable by any queue design -- R2's intensity dial is the fix, which
  is why matching follows delivery.
