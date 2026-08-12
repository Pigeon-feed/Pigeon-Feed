# Implementation plan - post-audit fixes

> **TEMPORARY FILE - DELETE BEFORE PUSHING TO GITHUB.**
> Everything durable in here must first be folded into `docs/` (there are already topic docs for
> every part of the architecture). Nothing in this file should reach a reviewer.


Working document. Companion to `AUDIT-TRACKER.md` (the findings). This file holds the
**decisions, the rules, and the sequencing**. Temporary - fold the durable parts into `docs/`
before deleting.

Repos, both inside `worktrees/pigeon-feat-improvments/`:
- `feed/` - branch `fix/feed-quality-audit` (from merged main)
- `bot/` - branch to be created from `feat/observability-dashboards`

**Discord is deferred** by decision. Not in any phase below. Revisit after everything else.

---

# PART 1 - THE RULES

These are product decisions, not implementation details. They outrank anything in the code.

### R1. The bot is a filter and a sorter, never a limiter
Its job is to analyse each job and route it into the pipes of the users it fits. If a job
matches a user, that job reaches that user. There is **no cap anywhere** - not hourly, not
daily, not per run.

### R2. Quantity and quality are ONE dial, chosen at onboarding
The user picks how much they want, and that single choice sets how *broad* the matching is.
There is no separate numeric limit.

| choice | matching behaviour |
|---|---|
| **Maximum** | broad matching. Every adapter. Widest net. Location and experience influence ranking but do not reject |
| **Medium** | narrower. Location must be a real match or remote/hybrid. Experience must overlap |
| **Best only** | broad matching REMOVED. Only specific, precise matches: exact location, overlapping experience, high score |

This is the mechanism that controls volume. A user who wants fewer jobs gets fewer *because the
matching is stricter*, never because a counter stopped it.

### R3. The 24-hour delivery window is a hard rule
Never widen it. Dev data only looks stale because fetching is not continuous; in production the
older jobs will already have been delivered.

### R4. Notification silencing: 3-minute window, per user
The first job in a window pings the phone. Every job after it inside that window arrives
**silently**. When the window lapses, the next job pings again and a new window opens.

Why 3 and not 5: the feed's delivery worker POSTs a batch roughly every 15 minutes and a batch
drains in under a minute, so any window longer than the batch gives the identical result - one
ping per batch. 3 degrades better: if delivery ever becomes more frequent, 3 still lets a
genuinely new job an hour later announce itself, where 5 starts swallowing pings the user wanted.
(This is about the feed's delivery CADENCE, which is a physical property. It is unrelated to the
bot's internal burst-silence logic, which is being deleted - see R5.)

### R5. Delete the existing burst logic
`_BURST_SILENCE_SECONDS` and the min-gap machinery go. R4 replaces them.

### R6. No job may be silently lost
If a job matches and cannot be sent right now, it waits and is sent later. It is never dropped,
and never recorded as delivered when it was not.

### R7. Onboarding is rebuilt, not patched
The current flow does not implement R2 and its behaviour does not match this plan. Replace it.

---

# PART 2 - THE TELEGRAM RATE LIMIT, AND THE QUEUE

**The constraint.** Telegram allows roughly **1 message per second to a single chat** and about
**30 messages per second across all chats**. Exceed it and Telegram returns 429. Today the bot
has no pacing and no retry, so uncapping without solving this would replace a visible cap with an
invisible one - exactly the failure R6 forbids.

**The agreed design (founder's, and it is the right one).** A **per-user queue** with a fast
path. Most users match a fraction of any batch and are nowhere near the limit, so they should be
sent immediately. Only users whose share of the batch would exceed the rate get queued and paced.

Mechanically that is one thing, not two: a per-user queue that drains at the rate limit *is*
an immediate send when the queue is empty. A user with 3 matching jobs receives them in about 3
seconds and it feels instant. A user with 200 receives them over about 3.5 minutes.

**Durability - the one thing that needs deciding.** If the queue lives only in memory, a restart
loses everything still queued, and the feed will never resend because it already got its HTTP
200. That violates R6.

Recommended: persist pending sends in a small Mongo collection and drain it with a worker.
Benefits beyond durability: it makes the real delivery outcome observable (fixes the "feed's
delivered count is 9x optimistic" finding), and it survives the Render free-tier restarts that
already break the analytics rollup.

Cost: one new collection, one drain worker, and the send path becomes asynchronous.

**Rate budget:** drain per user at 1 message/second; global ceiling 30/second across all users;
honour `Retry-After` on 429 rather than guessing.

## 2.1 MEASURED 2026-08-09 - the rate limit has never been hit, and why that does not settle it

All 3,262 real `pushed` events on PROD:

| Measurement | Value | Limit |
|---|---|---|
| Min gap between two messages to the SAME chat | **1.11 s** (zero gaps under 1 s) | ~1/sec |
| Max fan-out for one job | **15 users** | - |
| Global peak | **15 msg/sec** | ~30/sec |
| Per user per hour | max exactly **8**, hit 27 times, never exceeded | cap=8 |
| Per user per day | **79 user-days at exactly 20**, one at 40 | `moderate`=20 |

**The pacing is accidental, not designed.** The feed posts serially at 0.2 s and the bot does ~19
blocking Mongo round trips per alert on the event loop, so the bot physically cannot exceed
~1 msg/sec to one chat. **Fixing B28 (async Mongo) deletes that accidental limiter.** Removing the
caps (R1) and pushing immediately both raise the arrival rate at the same time. So the queue is
required for the system we are building, not for today's load.

**The binding constraint today is the daily cap of 20**, not the rate limit and not the hourly 8.
25 of 28 active users never set an intensity, and a missing intensity resolves to the `"moderate"`
key = 20. `PER_USER_DAILY_CAP` (12) is dead code.

## 2.2 MEASURED 2026-08-09 - what each storage option actually costs

Measured in the bot's own venv, Python 3.14.3, **10,000 users**:

| Option | Cost |
|---|---|
| `dict[int, float]` - rate limiter / `next_send_at` | **0.81 MB** (85 bytes/user) |
| Outbox of **job IDs**, 50 bursting users x 100 pending | **0.26 MB** |
| Outbox of **rendered messages**, same shape | **10.02 MB** (38x worse) |
| One parked `asyncio.Task` per user | **12.84 MB** (1,346 bytes/user) |

**A rate limiter is not a queue.** It holds timestamps, not messages, and losing it on restart is
harmless. The "no in-memory on Render" rule should apply to the *pending messages*, not to the
pacing table. Store **job IDs, never rendered HTML** - 38x cheaper, and re-rendering at send time
is free.

## 2.3 The cursor model - the only option whose storage does NOT grow with jobs x users

The founder's objection to Mongo is correct for a **per-user pending list**: it grows as
users x jobs. A **cursor** does not.

Two fields on the `telegram_users` document that already exists:

- `delivery_cursor` - timestamp: "served everything written before this point"
- `next_send_at` - when this chat may next receive

"What does user A still owe?" stops being stored and becomes a **query**: jobs written after A's
cursor, still fresh, in A's categories. Computed on demand, never persisted.

| Design | Storage growth |
|---|---|
| Per-user pending list (Mongo or Redis) | users **x** jobs - the founder's time bomb, correctly identified |
| **Cursor** | **2 fields per user.** Constant in job count |

**Limitation, and the resolution.** A cursor is one watermark, so it cannot express "sent job 5
but not job 3" - it must serve in order, which is oldest-first, which is B3. Resolution: per drain,
fetch everything past the cursor, **rank it, send best-first**, then advance the cursor past the
whole window. What did not clear the bar in that window is simply not sent - that is R2's breadth
dial, not a cap.

It also fits the product rules better. R2 (breadth), R4 (3-minute window) and R1 (no caps) are all
**per-user** rules, which are awkward inside today's job-centric loop and natural in a per-user
drain.

## 2.4 The founder's timer-and-flag idea - the flag works, the timer does not

- **The flag works and IS R4.** Store `notify_silent_until` on the user document. On each send,
  compare `now` against it. No task, no timer, no new storage, survives restart for free.
- **The timer does not.** One `asyncio.Task` per user costs 1,346 bytes (12.84 MB at 10k) and,
  decisively, **dies on every Render deploy** with no record of what it held. Replace N timers with
  **one** drain loop that sleeps until the earliest `next_send_at`.

## 2.5 Options considered and rejected

| Option | Verdict |
|---|---|
| Redis / Render Key Value | Works, textbook answer. Rejected for now: a paid dependency and a second failure mode for a buffer under 1 MB |
| SQLite on the bot's disk | **Blocked on a question:** Render free instances have an ephemeral filesystem wiped on every deploy. Needs a persistent disk. Ask the founder which plan the bot is on |
| A `pending_sends` collection in Mongo | **Rejected.** This is the per-user pending list under another name, with the same users x jobs growth |

## 2.6 Status - SETTLED 2026-08-11

The cursor model (2.3) was **rejected**. The agreed design is in **PART 9**, and it differs on
three points reached by measurement and by scope:

| Question | Where it landed | Why |
|---|---|---|
| Where pending work lives | **In-memory outbox per user, job IDs only** | Measured 0.26 MB for 50 bursting users. A restart rebuilds it from fingerprints |
| Bounded window (20/user)? | **Rejected** | Founder's call, and correct: it only earns its keep above a few thousand users. Revisit when bot memory on Render actually grows |
| Fingerprints | **Kept, TTL 45 days -> 48 hours** | They are what makes the in-memory outbox safe to lose. 48 h is all that can matter, since a job stops being deliverable at 24 h |

---

# PART 3 - PHASES

Ordering matters. Each phase depends on the ones above it.

## PHASE 0 - Correctness prerequisites (blocking)

Nothing else is safe until these are done.

**0.1 Fix the embedding model mismatch (a defect I introduced).**
The feed now writes job vectors with `bge-small-en-v1.5`; the bot still writes user
`interest_vector` with `all-MiniLM-L6-v2`. Cosine similarity between two different embedding
spaces is meaningless, and semantic is 40% of the match score.
- Move the bot to the same model and the same query prefix.
- BGE is asymmetric: the user's profile is the QUERY side and needs the prefix; the job is the
  passage side and does not.
- Regenerate every existing `interest_vector`. Jobs age out in 10 days and self-heal; user
  vectors never do.
- Add a test that pins both repos to the same model name, so they cannot drift again. There is
  already a precedent for this pattern with the experience vocabulary.

**0.2 Re-verify the bot findings against the correct copy.**
The audit ran against `projects/pigeon-bot-service`, which differs from this worktree. The
worktree already has PR #7 (`fix the fresher band, match every listed city, stop calling India
remote`), which plausibly closes W5, W8 and part of W6. Re-test each bot-side finding here and
update `AUDIT-TRACKER.md` to mark what is already fixed. Do not fix anything twice.

**Done when:** both repos embed with the same model, all user vectors are regenerated, and the
tracker reflects the true state of the worktree code.

---

## PHASE 1 - Location correctness (prerequisite for Phase 2)

Must come before the intensity dial. Medium and Best-only turn location into a **hard gate**, and
a hard gate on top of today's broken location data would reject Gachibowli for a Hyderabad user.
Fix the data first, then gate on it.

**1.1 One shared location vocabulary.** The feed and the bot each normalise locations with their
own incompatible logic and they disagree (`Secunderabad`, `Pune, Maharashtra`, multi-city order).
One canonical implementation, shared, with a contract test in both repos.

**1.2 Neighbourhood to parent city.** Gachibowli, Ameerpet, Secunderabad, Madhapur, HITEC City,
Kondapur, Nanakramguda, Whitefield, Powai, Andheri, Hinjewadi and the rest must resolve to their
parent city. The feed already has ~80 of these but wired only to an is-India yes/no gate. Reuse
that list as a *mapping*, not a boolean. Founder's explicit requirement: selecting Hyderabad must
match the literal place names employers actually type on Naukri.

**1.3 Every listed city counts.** A multi-city string must match if ANY of its cities match, not
just whichever the scanner hits first.

**1.4 State awareness.** ~20% of jobs are stored as a bare state. Map every state to its major
cities so a selected city matches its own state's postings, and - critically - so a *different*
state is recognised as different rather than scoring the same as a neighbouring suburb.

**1.5 Stop calling India remote.** Verify whether PR #7 already fixed this; if so, mark and skip.

**1.6 Non-India jobs.** Naukri never calls the is-India gate; Dubai, Nepal, UAE and DR Congo are
in the corpus. Apply the gate on the JobSpy path.

**Done when:** a Hyderabad user matches Gachibowli/Secunderabad/HITEC City at full strength,
does not match Rajasthan at all, and a Chennai user matches all 209 Chennai jobs.

---

## PHASE 2 - The intensity dial, and the onboarding rebuild

The heart of the work. Implements R2 and R7.

**2.1 Replace numeric caps with match breadth.** Delete `PER_USER_HOURLY_CAP`,
`ALERT_INTENSITY_DAILY_CAP` and `PER_USER_DAILY_CAP`. Replace with three levels that change
*how matching behaves*:

| level | location | experience | score floor | sources |
|---|---|---|---|---|
| Maximum | ranks only, never rejects | ranks only | low | all tiers |
| Medium | must match, or be remote/hybrid | must overlap | mid | trusted and above |
| Best only | must match exactly | must overlap | high | trusted and above |

Note what this buys: at Medium and Best, **a wrong city becomes a rejection**, which is the
founder's original complaint. The location fix and the volume fix are the same change.

**2.2 Decide the fate of the separate quality-bar step.** There is currently a `source_bar`
onboarding step ("verified" admits only 4.4% of jobs; the default "trusted" silently drops
34.6%). It is the same quality/quantity axis as the intensity dial and asking twice is confusing.
**Recommend folding it into the dial** and removing the separate step. NEEDS FOUNDER CONFIRMATION.

**2.3 Rebuild onboarding.** Not a patch. Current problems: step 2 (full-time vs internship) is
written and never read; stale buttons let setup complete with zero categories; `/start` mid-setup
wipes answers; `/preferences` deactivates an active user; the volume step advertises "no cap"
which is not true.
- Rewrite the step sequence to match this plan.
- Either wire step 2 to real behaviour or remove it. NEEDS FOUNDER DECISION.
- Buttons must carry a token so a stale tap cannot complete setup.
- `/start` must resume, never erase.
- `/preferences` must edit without deactivating.
- Every step must be re-enterable individually.

**2.4 Category vocabulary migration.** One real user has had zero alerts in nine months because
their saved category strings no longer exist. Migrate stored values to the current vocabulary and
add a startup reconciliation that reports any user whose categories match nothing.

**Done when:** a user can choose Maximum/Medium/Best-only, the behaviour differs measurably, no
numeric cap exists anywhere, and no user can finish onboarding in a state that matches nothing.

---

## PHASE 3 - Delivery - **DONE 2026-08-11** (specified in PART 9)

Steps 1-6 of 9.10 shipped, plus the restart recovery pass. Grafana panels (part of step 7)
deliberately deferred. See PART 10 for exactly what landed and what is left.

---

## PHASE 4 - Make failures visible

- ~~**4.1** The bot returns real counts instead of a bare 200~~ **DONE.** `/api/v1/job-alerts`
  returns `{accepted, matched, enqueued, failed}` and the feed logs the bot's own numbers.
- **4.2** Delivery run outcome must not log "ok" when 199 of 200 failed. *(retry sweep only)*
- **4.3** A fully blocked source must not report healthy with zero jobs.
- **4.4** Fix the analytics rollup: it double-counts, sleeps 24h before its first run, resets on
  restart, and has recorded 0 of 8 real clicks.
- **4.5** Grafana panels for the new delivery metrics. **Deferred by decision 2026-08-11** -- the
  metrics exist and are exported; only the dashboards are outstanding.

---

## PHASE 5 - Crash and hang safety - **DONE 2026-08-11**

- ~~**5.1** The message chunker infinite loop~~ **DONE.** Extracted to a pure `split_message`
  with the `<= 0` boundary fix plus a hard iteration ceiling.
- ~~**5.2** Database timeouts~~ **PARTLY DONE.** `socketTimeoutMS` / `connectTimeoutMS` set, and
  the per-job Mongo round trips largely removed by batch intake. **Still open:** the driver is
  still synchronous on the shared event loop.
- ~~**5.3** The connection singleton poisoned by one failure~~ **DONE.** Built locally,
  published last, so a failed connect retries.

---

## PHASE 6 - Feed-side correctness

- **6.1** ATS/Workday persist the board ETag before the pipeline writes, so a failed write loses
  those jobs permanently.
- **6.2** Scheduler misfire grace on every periodic job, not just source ticks.
- **6.3** The `delivered` flag is insert-only, so turning a deliver switch on later never rescues
  the jobs ingested while it was off.
- **6.4** Embedding sweep head-of-line blocking - one bad document stops the sweep forever.
- **6.5** Dedup key includes location, so the same job from two boards is written twice.
- **6.6** Experience extraction: seniority label overriding a senior title; company age read as a
  requirement.
- **6.7** Category classifier: "Graphic Design" filed as UI/UX; "development" not recognised
  where "developer" is.

---

## PHASE 7 - Security

- **7.1** Open redirect - no scheme or host check on the click destination.
- **7.2** Hardcoded fallback secret committed to the repo; config validation does not require the
  real one.
- **7.3** `Bearer None` authenticates when the API key is unset; comparison is not timing-safe.
- **7.4** Unbounded request body and no rate limit on intake.
- **7.5** Short link IDs - 237 characters down to about 49, and it stops leaking the recipient's
  Telegram user ID.

---

# PART 4 - OPEN DECISIONS

| # | Question | Recommendation |
|---|---|---|
| D1 | Queue durable in Mongo, or in-memory? | **Mongo.** In-memory violates R6 on restart |
| D2 | Fold the separate quality-bar step into the intensity dial? | **Yes.** Same axis, asking twice confuses |
| D3 | Onboarding step 2 (full-time vs internship) - wire it or remove it? | Founder's call |
| D4 | Exact thresholds for Maximum / Medium / Best-only | Propose after Phase 1, measured against real jobs rather than guessed |

---

# PART 5 - LOG

| date | decision |
|---|---|
| 2026-08-09 | No caps anywhere. The bot is a filter and sorter, not a limiter |
| 2026-08-09 | Volume is controlled by match breadth, chosen once at onboarding |
| 2026-08-09 | 24-hour delivery window is a hard rule, never widened |
| 2026-08-09 | Notification silencing 3 minutes per user, first job pings, rest silent |
| 2026-08-09 | Old burst-silence and min-gap logic deleted |
| 2026-08-09 | Per-user queue with a fast path solves the Telegram rate limit |
| 2026-08-09 | Onboarding rebuilt from scratch, not patched |
| 2026-08-09 | Discord deferred until everything else is done |

---

# PART 6 - FOUNDER CONTEXT CAPTURED 2026-08-09 (do not lose)

Given as context for LATER phases. **Not to be acted on yet.** Recorded verbatim in substance so
no future session re-litigates it.

## 6.1 The delivery queue - constraints that rule out both obvious answers

The bot runs on **Render.com on very low resources**. That kills both options I proposed:

- **In-memory is not an option.** No headroom on that instance to hold queues.
- **Mongo is not wanted either.** Two reasons given: a round trip per message adds latency
  between sends, and storing a queue per user is resource-draining in its own right.

The deeper objection, and it is the right one: **queues are per user, not shared.** One global
queue would be fine; N user queues grow with the user base multiplied by incoming job volume, and
that is the dimension that explodes.

Founder's own sketch, offered as a starting point rather than a conclusion: keep a flag on the
user model (or similar) that records whether that user is currently "available" to receive. When
delivering, check it; if available, send immediately; if not, set a timer and let it send after
the wait. Their own assessment: *"I also don't think this will work"* - so treat it as an idea to
improve on, not a spec.

The observation underneath it IS sound and should shape the answer: **no single user matches
every job in a batch.** Of 200 incoming jobs a given user might match 50-60%. So most users never
approach the rate limit and should simply be sent to directly. Only users whose share of a batch
would exceed the limit need pacing at all. The mechanism should therefore cost nothing for the
common case and only engage for the heavy one.

**Action:** research a solution that is genuinely cheap on a small Render instance. Not now.

## 6.2 The source bar is wanted - my "fold it into the dial" recommendation is REJECTED

I proposed merging it into the intensity dial. That was wrong, and here is the reasoning:

Platforms differ in reputation and in what applying actually does. An **ATS board application
goes straight into the recruiter's own database** - that is the best possible outcome for the
user. Applying through a lower-reputation aggregator is a weaker action. As more platforms are
added this spread widens, so the user needs a way to say which tiers they will accept.

It goes further than platform: **within ATS boards, companies vary too.** Reputation, job
quality, and posting frequency all differ, and a source bar could reflect company quality, not
only platform quality.

**Action:** design this properly as its own piece of work. It is not a duplicate of the volume
dial - one is about how much, the other is about what is worth applying to.

## 6.3 Onboarding and matching need real re-engineering, not patches

Stated plainly: the current onboarding is not properly there and its behaviour does not match
the plan. Everything gets replaced, not adjusted.

- **Full-time vs internship** needs thought, not just wiring. Decide what it should mean.
- Onboarding must be **frictionless** - as few frictional steps as possible, while still
  collecting what matching genuinely needs.
- **Location, experience and category matching are all "not properly there"** and need
  re-engineering, not tuning.
- **Embedding must be part of the match**, not a bolt-on. The semantic signal should do real
  work alongside the structured rules.

This is why the later phases were deliberately left unplanned: the founder has thoughts still
forming, and planning them now would lock in the wrong shape.

## 6.4 How to work through this

- One thing at a time. Finish it, commit it, then discuss the next.
- Do not plan all phases up front. Several current behaviours are "rigid and not ideal" and must
  be reconsidered before anything downstream is designed.
- No rush. Correctness over speed.

---

# PART 7 - COMPLETED

## PHASE 0 - DONE 2026-08-09

**0.1 Embedding model mismatch - FIXED.**

- `feed/src/config.py` now owns `EMBEDDING_MODEL`, `EMBEDDING_DIM`, `EMBEDDING_QUERY_PREFIX` as
  the single source of truth. `feed/src/pipeline/embed.py` reads all three from Config instead of
  holding literals.
- `bot/core/config.py` mirrors the same three values, with a comment stating they must match.
  `bot/telegram_service/user_vector.py` reads them from Config.
- The user profile now carries BGE's **query prefix** (a user profile is the search side; a job
  posting is a passage). Applied inside `_embed`, the one place a profile becomes a vector, so no
  caller can forget it.
- Bot embedder also pinned to `threads=1`, matching the feed - same ONNX arena reason.

**Verified:** feed and bot both report `BAAI/bge-small-en-v1.5`, 384 dim, identical prefix.
Feed 1,852 tests pass, bot 167 tests pass.

**0.2 Re-embedding tool - `feed/tools/reembed_user_vectors.py`.**

Nothing hardcoded. Model comes from `Config.EMBEDDING_MODEL`; the profile text comes from the
bot's own `build_profile_text`, loaded by file path so the tool cannot drift from the code it
repairs. Refuses to run if the two repos disagree about the model or the dimension. Dry run by
default, `--apply` to write.

**Applied:** both users re-embedded, 0 failures. One of the two had **no vector at all** before
and now has one. Vector hashes changed, dimension 384 confirmed.

**Still outstanding from Phase 0:** a contract test pinning both repos to the same model name
(0.1's last bullet), and 0.2 of the original plan - re-verifying the bot findings against this
worktree copy rather than the one that was audited.

---

# PART 8 - THE THROTTLE INVENTORY (measured 2026-08-09)

Every timer, cap and gate between "adapter fetched a job" and "bot received it", judged as
**REAL** (a genuine external or resource limit) or **FAKE** (an artificial wait that buys nothing).

## 8.1 The measurements everything below rests on

**Embedding throughput, bge-small, pinned to ONE core** (matching the 1-OCPU server; the
unpinned 16-core run was noisier and slower, so these are the numbers to trust):

| threads | batch | jobs/s | ms/job | 901-job burst |
|---|---|---|---|---|
| **1** | **16 (current)** | **25.2** | **39.6** | **35.7 s** |
| 1 | 32 | 22.7 | 44.0 | 39.7 s |
| 1 | 64 | 17.4 | 57.6 | 51.9 s |
| 1 | 128 | 18.1 | 55.4 | 49.9 s |
| 2 | 64 | 42.1 | 23.8 | 21.4 s |
| 4 | 64 | 69.8 | 14.3 | 12.9 s |

**The current setting is the fastest single-thread configuration tested.** A bigger batch is
SLOWER on one core. This also confirms the ~23 docs/s in the `embed.py` comment.

**The real burst size** - jobs written per minute:

| Cluster | p50 | p90 | p99 | max | biggest single source-minute |
|---|---|---|---|---|---|
| dev | 3 | 73 | 477 | **521** | naukri 521, indeed 477, internshala 450 |
| PROD | 2 | 24 | 95 | **901** | **smartrecruiters 899**, internshala 187, lever 183 |

So the founder's worst case is real: **one tick can write ~900 jobs.** At 25 jobs/s that is
**36 seconds of embedding**, not 500 s. The 5 s/job guess is off by about **125x**.

## 8.2 The verdict on every throttle

| # | Throttle | Value | Verdict | Reasoning |
|---|---|---|---|---|
| T1 | Source ticks | ats/niche/jobspy 2 min, workday 10 min, wellfound 180 min | **REAL - keep** | Board rate limits + the burstable OCI shape. Documented: 800-per-30-min became a 30-second burst at 60-75% CPU with 52% steal. Same throughput, lower peak |
| T2 | `offset_seconds` + ±5% jitter | 0/20/40/60/100 s | **REAL - keep** | Without both, ats and niche co-fire forever and rebuild the burst in miniature |
| T3 | Blocking pool | 5 workers | **REAL - keep** | Measured duty cycle ~150% of one slot. Inline embedding will add to a tick's slot hold - budget for it |
| T4 | **Embed sweep interval** | **3 min** | **FAKE on the critical path** | Work takes 36 s at the worst burst ever recorded, 0.08 s typical. The tick adds 90 s median / 180 s worst wait for that. **Embed inline in `pipeline.ingest`; demote the sweep to a retry** |
| T5 | `_ORT_THREADS=1`, `_EMBED_BATCH=16` | 1 / 16 | **REAL - do NOT change** | Measured fastest single-thread config AND the memory decision (852 MB -> 308 MB). `--cpus=1` is a CFS quota, not a core mask, so ORT started 16 arenas. More threads on 1 OCPU buys contention |
| T6 | Detail-enrich sweep | 4 min, 40/sweep | **REAL but currently DEAD** | **0 `detail_status: pending` rows on BOTH clusters.** It gates nothing today. It is network-bound through the shared LinkedIn phone pacer, so it cannot be shortened without breaking the pacer decision |
| T7 | `DELIVER_DETAIL_GRACE_MINUTES` | 20 min | **DEAD - but keep the clause** | Same reason: 0 pending rows. Costs nothing. **Must not delay the new inline push for the 100% of rows that never owe a detail** |
| T8 | **Delivery tick** | **15 min** | **FAKE - remove** | The founder's main target. Pure wait. No external limit justifies it |
| T9 | `DELIVERY_MAX_PER_RUN` | 200 | **FAKE for new jobs, REAL for the retry sweep** | Saturated at exactly 200/200 on 2026-08-09 03:45. Irrelevant once the push is inline; keep it on the retry path |
| T10 | `DELIVERY_PACE_SECONDS` | 0.2 s | **REAL-ish - keep on the retry path** | It paces at the bot, which has no rate limiter of its own yet |
| T11 | `MAX_DELIVER_AGE_HOURS` | 24 h | **REAL - keep** | R3, a hard product rule |
| T12 | APScheduler misfire grace | sources 1 cadence; **embed/detail/delivery = 1 second (default)** | **REAL BUG - fix (B22)** | A run that cannot be dispatched within 1 second is dropped, not deferred. 5 workers shared |
| T13 | Proxy per-phone pacer + `PROXY_SITE_HOURLY_CAP` naukri 300 | - | **REAL - keep** | External IP limits. An IP that spent ~2,000 requests was still refused an hour later |
| T14 | Bot hourly cap 8 / daily caps | 8 / 100000-40-20-10 | **To be removed under R1** | Separate phase; not part of the feed-push work |

## 8.3 Why embedding goes inline but delivery does NOT

Both are "remove the tick", but they are different kinds of work:

- **Embedding is CPU, bounded, local.** 36 s at the worst burst ever recorded, against a 120 s
  tick. It fits inside the source tick's own thread with no new machinery. The model is already a
  loaded singleton, so inline costs **no extra memory**.
- **Delivery is network, unbounded, remote.** 901 jobs x one HTTP POST each (15 s timeout) would
  hold a blocking-pool slot for minutes and could stall a source tick outright.

So delivery gets a **dedicated long-lived worker thread fed by an in-process hand-off queue**, not
a scheduled poll:

1. `pipeline.ingest` finishes a batch. It already holds the written documents in `survivors` and
   currently throws them away, returning only counts.
2. It embeds them inline, then hands the ids to the delivery queue. **The source tick returns
   here** - it never waits on the bot.
3. One delivery worker thread drains that queue continuously and POSTs.
4. `jobs.delivered = false` in Mongo stays the **durable backstop**. The 15-minute sweep is demoted
   from "the delivery mechanism" to "a retry for anything the queue lost" - a restart, a failed
   POST, a job written before this change.

This satisfies the founder's rule directly: once a job has everything it needs, nothing waits.
A long queue is fine - it drains continuously instead of parking until the next quarter hour.

## 8.4 Ordering constraint that must not be broken

A job must be embedded **before** it is delivered, or the bot scores it with no semantic signal.
Today nothing enforces this: `deliverable_q` has no embedding condition, so a job written at
minute 0 and delivered at minute 5 can beat the embed sweep. Inline embedding makes the ordering
structural rather than a race.

(Note: the 55%-missing-semantic finding N2 is **not** caused by this. Job vectors are 100%
present on both clusters. The cause is that **25 of 28 active users have no `interest_vector`** -
see LOG.md.)

## 8.5 What this does NOT fix

**83.7% of PROD jobs and 54.5% of dev jobs were already older than the 24-hour window at the
moment they were written.** No amount of push speed reaches those. That is a source-freshness
problem and it belongs to the matching phase.

---

# PART 9 - DELIVERY: THE IMPLEMENTATION PLAN

Settled 2026-08-11. This replaces PHASE 3. Every number below was measured; where it was not, it
says so.

## 9.0 What is wrong today, in one table

| # | Today | Cost |
|---|---|---|
| D1 | Delivery is a **15-minute poll** | up to 15 min of pure wait, and a dropped tick loses the whole window (misfire grace is 1 second) |
| D2 | **One HTTP POST per job**, 0.2 s apart | 901 jobs = 901 round trips + **3 minutes of pacing sleep** before the first Telegram message |
| D3 | The bot does **~19 Mongo round trips per job**, synchronously, on the event loop | 901 jobs ~ **17,000 round trips**; audited worst case ~97 s for one alert, unbounded if a connection hangs |
| D4 | Scoring is a **pure-Python 384-float loop** per (job, user) pair | measured: 27.5 s at 1,000 users, **134 s at 5,000** - and it freezes `/health` with it |
| D5 | Sends are `asyncio.gather` over every matched user, **no rate limiter** | works only because D3 accidentally serialises it. Fixing D3 removes the accident |
| D6 | Caps: hourly 8, daily 20 | the real reason users see 15-20 jobs/day. **79 prod user-days sit at exactly 20** |
| D7 | Batch sorted **oldest-first**, capped at 200 | one source fills the batch; Internshala/Unstop/SmartRecruiters have delivered **0 jobs ever** |
| D8 | The message chunker can **infinite-loop** | reproduced: freezes the whole process, `/health` included |
| D9 | A `BadRequest` send is counted as **delivered** | and fingerprinted for 45 days, so it never retries |
| D10 | Fingerprint TTL **45 days** vs the feed's 21-day new-cycle re-delivery | the bot silently overrides a deliberate feed decision for 24 days |

## 9.1 The shape

```
FEED                                        BOT
  pipeline.ingest
    classify -> dedup -> embed -> write
         |
         +--> hand-off queue (in-process)
                    |
              sender thread ---- ONE POST, whole batch ---->  /api/v1/job-alerts
                                 (jobs incl. their vectors)         |
                                                                    v
                                                       score the BATCH as a matrix
                                                                    |
                                                                    v
                                                       per-user in-memory outbox (job IDs)
                                                                    |
                                                                    v
                                                       one sender loop, token buckets
                                                       1/sec per chat + ~28/sec global
                                                                    |
                                                                    v
                                                       Telegram  ->  fingerprint (48 h)
```

Two durable backstops, both of which already exist: `jobs.delivered=false` on the feed side, and
the 48-hour fingerprints on the bot side. **No new collection.**

## 9.2 Feed side

**9.2.1 Push at the end of ingest, not on a poll.** `pipeline.ingest` already holds the written
rows. It hands their ids to an in-process queue and returns. **The source tick never waits on the
bot** - a POST is network work with a 15 s timeout, and 901 of them would hold a blocking-pool
worker for minutes.

**9.2.2 One long-lived sender thread** drains that queue continuously. Not a scheduled job: a
scheduled job re-introduces exactly the wait we are removing.

**9.2.3 One POST per batch**, not per job. New endpoint `/api/v1/job-alerts` (plural). The old
singular endpoint stays until the bot is deployed, then goes.

**9.2.4 The payload carries the vector.** The bot currently re-fetches every job from Mongo just
to read its `embedding`. Sending it removes ~901 round trips for free. Add `embedding` (base64
float32), `source` and `quality_tier` - the three fields the bot re-reads today.

**9.2.5 The 15-minute poll is demoted to a retry sweep.** It picks up only what the push failed to
deliver: a bot restart, a failed POST, rows written before this change. Same query, same
`delivered=false` flag. Its misfire grace becomes one full cadence (D1).

**9.2.6 Round-robin the retry batch across sources** (D7). Oldest-first lets one source own the
window. Interleave by source so a backlog in one cannot starve the rest.

**9.2.7 Batch size.** The push sends whatever the tick produced - no cap. `DELIVERY_MAX_PER_RUN`
survives on the retry path only, where a cap is genuinely wanted (draining a backlog gently).

## 9.3 Bot side - intake and scoring

**9.3.1 Accept a list.** `POST /api/v1/job-alerts` takes `{jobs: [...]}`. Validate with a real
schema - `ProcessedJobAlert` exists and is imported but never used, and the untyped `dict` is the
door D8 comes through. Bound the list length and the body size (S6: 32 MB is currently accepted
*before* the API key is checked).

**9.3.2 Load subscribers ONCE per batch,** not once per job. One query per distinct category.

**9.3.3 Score the whole batch as a matrix.**

```
job_vectors (J x 384)  @  user_vectors.T (384 x U)  ->  (J x U) semantic scores
```

Measured, one verified core, BLAS pinned to 1 thread:

| users | pairs | today | as a matrix | speedup |
|---|---|---|---|---|
| 28 | 25,228 | 0.8 s | 0.4 ms | 2,185x |
| 250 | 225,250 | 6.7 s | 2.0 ms | 3,255x |
| 1,000 | 901,000 | **27.5 s** | 10.6 ms | 2,588x |
| 5,000 | 4,505,000 | **134 s** | 55.0 ms | 2,441x |

Experience and location stay per-pair - they are cheap string and range work, not float loops -
but they run on the candidates that survive the semantic pass, not on every pair.

**CORRECTION, 2026-08-11 (measured after implementing it).** The table above is the ARITHMETIC
ceiling: a single matrix multiply over pre-stacked matrices versus per-pair Python. What step 2
actually shipped re-stacks the user matrix on every call, because the bot still receives one job
per request. Measured end to end, one job against N users, warm decode cache:

| users | shipped | scalar | speedup |
|---|---|---|---|
| 25 | 0.07 ms | 0.74 ms | 9.9x |
| 250 | 0.51 ms | 7.45 ms | 14.6x |
| 1,000 | 2.61 ms | 30.09 ms | 11.5x |

So a 901-job burst at 1,000 users goes **27 s -> ~2.4 s**, not to milliseconds. The rest of the
gap closes in step 4-5, when the batch endpoint lets the matrix be stacked once per batch instead
of once per job. **Do not quote 2,400x as shipped.**

**9.3.4 Cache the user matrix.** Users change rarely. Build once, rebuild on a preference change.
**14.6 MB at 10,000 users**, measured. The rebuild is O(users) and off the request path.

**9.3.5 Pin BLAS to one thread.** `OMP_NUM_THREADS=1` and friends, set before numpy imports.
Render gives fractional CPU, and letting OpenBLAS spawn one thread per apparent core thrashes.
Not theoretical: it corrupted the first run of the table above (1150x at 28 users, 6x at 250,
which is impossible as a trend).

**9.3.6 Return 200 after ENQUEUE, not after sending,** with a real body: `{accepted, matched,
enqueued}`. Today all seven distinct outcomes return the same 200 and the same body (B20), which
is why the feed's `delivered` count is ~9x optimistic (B9).

## 9.4 Bot side - the outbox and the sender

**9.4.1 One outbox per user, holding job IDs only.** Not rendered HTML - measured 38x cheaper
(0.26 MB vs 10.02 MB for 50 users x 100 pending). **Continuous, not windowed**: the bounded-window
idea was rejected as over-engineering at this scale.

**9.4.2 One sender loop** for all users, with two token buckets:

| bucket | rate | why |
|---|---|---|
| per chat | 1 msg/sec | Telegram's per-chat limit |
| global | ~28 msg/sec | just inside the ~30/sec limit |

Pace **proactively**. `Retry-After` is the seatbelt, not the steering: a 429 must mean something
unexpected happened, not be the normal control loop. Equally, do not run far below the limit -
that is throughput thrown away for nothing.

**9.4.3 A heavy user cannot block a light one.** The limit is per chat, so a user with 300 pending
drains over ~300 s while a user with 3 pending finishes in ~3 s. Independent by construction.

**9.4.4 Render the message at send time,** from the job id. Keeps the outbox tiny, and a formatter
change applies to everything still queued.

**9.4.5 Restart recovery.** The outbox is memory and is lost. It is **rebuilt, not restored**:
fresh jobs (< 24 h) that match the user, minus their 48-hour fingerprints. This is the only reason
fingerprints still exist - see 9.6.

## 9.5 Caps out, silencing in

**9.5.1 Delete the hourly cap, the daily cap and `ALERT_INTENSITY_DAILY_CAP`** (R1, D6). This is
what makes the real 15-20 jobs/day number go away. It also deletes B18 (the read-send-write cap
race) and N14 (the cap check failing open) - they cease to exist rather than being fixed.

**9.5.2 Delete `_BURST_SILENCE_SECONDS`** and its in-memory `_last_send_time` (R5). For the record
it is **8 seconds, not 5 minutes**, and it resets on every restart.

**9.5.3 The 3-minute silencing window (R4) is a timestamp, not a timer.** `notify_silent_until` on
the user document: on send, if `now < notify_silent_until` send with `disable_notification=True`,
otherwise ping and extend the window by 3 minutes. Survives restart for free, and needs no task
per user - measured, one parked `asyncio.Task` per user is 1,346 bytes and dies on every deploy.

## 9.6 Fingerprints: 45 days -> 48 hours

**Why they survive at all:** they are what makes the in-memory outbox safe to lose. Without them a
restart either re-sends the last 24 hours to everyone or drops whatever was queued, and R6 forbids
the second.

**Why 48 hours is the right number:** a fingerprint can only prevent a send that would otherwise
happen, and a job stops being deliverable at 24 hours (R3). Nothing between 48 hours and 21 days
needs the bot's protection, because the feed's `seen_jobs` ledger already drops a repeated
`dedup_key` inside 21 days and the `delivered` flag pushes each job exactly once.

**What it fixes (D10):** past 21 days the feed *deliberately* re-delivers as a new hiring cycle,
and the 45-day fingerprint silently ate that for another 24 days. Two components disagreed and the
bot won by accident.

| | 45 days | 48 hours |
|---|---|---|
| 1,000 users x 50/day | 389 MB | **18 MB** |
| 10,000 users x 50/day | 3.9 GB | 181 MB |

Measured at **181 bytes/document** from 5,015 real prod documents. (The dev figure of 1,995
bytes/doc is 78 documents sitting in minimum-sized extents - ignore it.)

**What it does NOT do, and never did:** the Accenture case - same role, same company, different
city - has a **different `dedup_key`**, because the key includes location. The fingerprint never
matched those, and no TTL changes that. Collapsing them is a `dedup_key` decision in the feed,
deliberately deferred to a later iteration.

## 9.7 The safety fixes delivery depends on

Pushing more messages through a send path containing these would multiply them, so they land in
the same phase.

- **D8 - the chunker infinite loop.** `rfind("\n", 0, LIMIT)` returns **0** when the remaining
  text starts with a newline, so it appends `""` forever without consuming input. That is exactly
  why it only hangs when the long field is *not* the first line. Fix: `if split_idx <= 0:
  split_idx = TELEGRAM_MAX_MESSAGE_LENGTH`. Reproduced - a 0.1 s heartbeat got 0 ticks in 3 s.
- **D9 - `BadRequest` counted as delivered.** It is caught and the function returns normally, so
  the one error meaning "your message is broken" is the one recorded as success. `RetryAfter`,
  `TimedOut` and `Forbidden` are all handled correctly already.
- **B27 - `Database` singleton poisoning.** After one failed connect, every later call gets a
  half-built cached object; the subscriber lookup swallows the `AttributeError` and the service
  logs "no subscribers" and returns 200 forever, until restart.
- **B28 - synchronous Mongo on the event loop.** 9.3.2 and 9.3.3 remove most of the round trips;
  what remains moves off the loop. Set `socketTimeoutMS` - it is currently `None`, which is what
  makes the worst case unbounded rather than merely slow.
- **N15 - Discord skipped when Telegram raises.** They share one `try`. Separate them so the new
  batch path cannot inherit it.

## 9.8 Observability

- `delivery_batch_pushed{jobs}` on the feed; `job_alerts_received{jobs}` on the bot.
- Histograms: `first_seen -> enqueued`, and `enqueued -> sent`. The second is the one the rate
  limiter governs. Neither exists today.
- Gauges: total outbox depth, deepest single user, global token-bucket utilisation.
- `alerts_sent{status}` becomes trustworthy once D9 is fixed (N16: the failed bucket currently
  under-counts, because rejects land in the delivered bucket).
- **A 429 logs at WARNING with the endpoint and `retry_after`.** If it is not rare, the pacing is
  wrong - that is the feedback loop 9.4.2 depends on.

## 9.9 The one thing this design does not solve

If a user's **sustained** match rate exceeds 1 job/second, their outbox grows without bound and no
queue design saves it. That is not an engineering problem - it is matching being too broad, and
**R2's intensity dial is the fix**. Worth stating plainly: the dial is not only a user preference,
it is the backpressure mechanism for delivery.

So delivery can be built first, and the architecture holds either way - but its worst case is not
knowable until the dial exists.

## 9.10 Order of work

| # | Step | Independently shippable? |
|---|---|---|
| 1 | 9.7 safety fixes (chunker, BadRequest, singleton, timeouts) | **Yes** - ship first, they are bug fixes |
| 2 | 9.3.3-9.3.5 matrix scoring, cached user matrix, BLAS pinning | **Yes** - pure speedup, identical behaviour |
| 3 | 9.6 fingerprint TTL 45 d -> 48 h | **Yes** - one config value plus an index change |
| 4 | 9.2 feed batch push + 9.3.1-9.3.2 bot batch intake | Together, both repos |
| 5 | 9.4 outbox, sender, token buckets | After 4 |
| 6 | 9.5 caps out, 3-minute silencing in | After 5 - **uncapping before the sender exists would replace a visible cap with 429s** |
| 7 | 9.8 observability | Alongside 4-6 |

Steps 1-3 are safe to land immediately and make everything after them measurable.

## 9.11 Done when

- A job written by the pipeline reaches a matching user's phone **in seconds, not the 15-45 minutes
  it takes today**, with no scheduled wait anywhere in the path.
- A 901-job burst is scored in **milliseconds, not 27+ seconds**, and never blocks `/health`.
- A user matching 300 jobs receives **all 300**, paced, with **one notification per 3 minutes**.
- A user matching 3 jobs receives them in ~3 seconds regardless of what any other user is getting.
- **No cap anywhere** (R1), and nothing is silently dropped (R6).
- A bot restart mid-drain loses nothing and duplicates nothing.
- 429s are rare enough to be an alert rather than a control mechanism.

---

# PART 10 - WHAT SHIPPED, AND WHAT IS LEFT (2026-08-11)

## 10.1 Delivery - DONE

| Step (9.10) | Status | What landed |
|---|---|---|
| 1. Safety fixes | **DONE** | chunker (`split_message`, `<= 0` + iteration ceiling), `BadRequest` no longer counted as delivered, `Database` singleton publishes last, Mongo socket/connect timeouts |
| 2. Matrix scoring | **DONE** | `scoring/vector_ops.py`, decode cached on raw bytes, BLAS pinned in `core/blas.py`. **11-15x, not the 2,400x ceiling** - see the correction in 9.3.3 |
| 3. Fingerprint TTL | **DONE** | 45 days -> 48 hours, index drop-and-recreate verified on dev |
| 4. Batch push + intake | **DONE** | feed pusher thread + `POST /api/v1/job-alerts`; payload carries the vector, source and quality tier |
| 5. Outbox + sender | **DONE** | per-user outbox (ids + a small score tuple), one sender loop, token buckets 1/sec per chat and 28/sec global |
| 6. Caps out, silencing in | **DONE** | hourly 8 and daily 20 deleted (R1); `_BURST_SILENCE_SECONDS` deleted (R5); `notify_silent_until` timestamp (R4) |
| 7. Observability | **PARTLY** | metrics + structured events shipped; **Grafana panels deferred by decision** |
| (added) Restart recovery | **DONE** | `recover_outbox` derives the pending set from fresh jobs minus fingerprints |

**Audit rows closed by this work:** B1, B2, B9, B12, B13, B18, B20, B22 (delivery only), B27,
B28 (partly), B29, N14, N15, N16, N17.

**Verified on dev, end to end:** 30 jobs ingested -> embedded -> pushed as one batch -> vector
survived (sem 0.866) -> 30 enqueued -> 30 sent, 1 ringing and 29 silent. Restart simulated
mid-drain: 8 sent, 4 lost from memory, 4 recovered exactly, 12/12 with no duplicates.

## 10.2 What is left, in the order it matters

### A. MATCHING - the biggest open block, and the next phase

The caps are gone, so **the relevance floor and the guards are now the only things controlling
volume.** That makes these urgent rather than merely wrong.

| # | Finding | Note |
|---|---|---|
| **N2** | **25 of 28 active prod users have NO `interest_vector`** | 40% of the score silently dropped for 89% of users. Root cause found: `rebuild_user_vector` is only called from the Confirm tap and the free-text reply, and nothing backfills |
| **N1** | No location value can cause a rejection | W3's fix made the 0.15 floor unreachable; the minimum is 0.40, which always clears the floor |
| W1, W2, W4, W6 | Wrong-city jobs delivered; a missing location outranks a wrong city; neighbourhoods score 0.40; a bare state scores 1.0 | 25 of 67 real delivered alerts went to a city the user never chose |
| N3 | The semantic signal has almost no range | cosine spans 0.15 across the corpus - a near-constant multiplier, not a ranker |
| N4 | The fresher/junior guard tests only the lower bound | 1,386 of 5,358 jobs pass a freshers-only filter |
| B14, M1, N5 | Dead category names, `Delhi/NCR` matches 0 jobs, two location buttons are empty by construction | 7 prod users store `Delhi/NCR`; 12 store the typo `Banglore` |
| W9-W13, W15, W17 | Feed-side experience and category defects | senior roles banded entry, company age read as a requirement, "Graphic Design" filed as UI/UX |

### B. ONBOARDING - R7, rebuilt not patched

B15 (`/start` mid-setup erases answers; **2 of 28 active prod users are in that dead state**),
B16, B19 (**89 of 165 real instant cards score below the floor**), M4, N6, N7, N8, N9.

R2's intensity dial lives here, and 9.9 is the reason it matters to delivery: the dial is the
backpressure mechanism. Until it exists, a user whose sustained match rate exceeds 1 job/sec has
an outbox that grows without bound, and no queue design fixes that.

### C. SECURITY - Phase 7, untouched

S1 (open redirect - `javascript:alert(1)` round-trips), S2 (`pigeon-dev-secret` committed),
S3 (`Bearer None` authenticates), S5 (Discord markdown injection), S6 (32 MB accepted **before**
the API key is checked), S7 (job links leak the recipient's Telegram id), N10, N11.

S6 is now partly mitigated on the batch endpoint (`MAX_JOBS_PER_BATCH`), but the body is still
parsed before auth.

### D. FEED-SIDE CORRECTNESS - Phase 6

B21 (ETag persisted before the write, so a failed write loses those jobs), B23 (`delivered` is
insert-only), B24, B25 (**now moot** - the embedding sweep is gone), B26, M7, M8.

### E. SMALLER, STILL OPEN

- **B28 remainder** - the Mongo driver is still synchronous on the shared event loop.
- **4.2** - the retry sweep still logs `ok` when 199 of 200 fail.
- **4.4** - the analytics rollup double-counts and has recorded 0 of 8 real clicks.
- **U1** - link length: 246-char median against a 90-char job URL.
- **Grafana panels** for the delivery metrics (deferred).
- **Discord** - deferred by decision until everything else is done.

## 10.3 Two things to decide before matching starts

1. **`dedup_key` includes location**, so the same role in two cities is two keys and two
   deliveries. The founder's Accenture case. Deferred by explicit decision; it is a feed-side
   decision, not a bot one.
2. **The relevance floor is now load-bearing.** With no caps, it and the guards are the only
   volume control until R2's dial exists. Worth measuring what the floor actually admits on prod
   before tuning anything else.

---

# PART 11 - MATCHING: RESEARCH AND IMPLEMENTATION PLAN

**v3, 2026-08-12.** v1 and v2 are superseded. **PART 12 supersedes 11.5 (negatives), 11.8 (the M-step names) and the algorithm decision in 11.4** -- read it alongside this. v3 replaces the proposed algorithm after deeper
research: **LinUCB is the wrong tool here and I was wrong to lead with it** (11.3). It also drops
every dependency on tech stack and salary, and makes reputation a slot the code fills in later.

## 11.0 The product goal

A job seeker opens LinkedIn, then Naukri, then three more. Log in, set filters, scroll, read
title / company / experience / tags, decide, repeat. Half an hour per platform, **two to three
hours to cover them all, every day.**

Pigeon deletes that. The user looks at the feed and thinks *"this one fits, I'll apply."* No
scrolling, no second search. **The feed IS the shortlist.**

Not "send fewer jobs" — send only what they want, so there is nothing to scroll past.

## 11.1 The data we actually have

Every signal below was measured on prod. Anything not listed here does not exist and must not be
designed around.

| field | coverage | usable? |
|---|---|---|
| `title` | 100% | **yes** — the strongest single field |
| `company` | 100%, 3,335 distinct | **yes** |
| `category` | 100%, 8 values | yes |
| `experience_required` | ~75% | yes |
| `location` | 100% | yes |
| `job_type` | 100% but **9+ spellings of the same thing** | **yes, after canonicalisation** |
| `source` / tier | 100% | yes |
| `published_time` / `first_seen` | 100% | yes — freshness |
| `job_summary` | 100% | yes, as embedding input |
| `tech_stack_must_have` | **0 of 9,323** | **NO. Do not depend on it** |
| `salary_range` | **0 of 9,323** | **NO. Do not depend on it** |
| company reputation | does not exist | **NO — but leave the slot (11.6)** |

**`job_type` is real signal, not a default.** Prod: 72.4% full-time, **19.8% internship** (1,841
jobs), 1.7% contract, 0.2% part-time. But it is stored as `Full-time`, `Full time`, `Full-Time`,
`FullTime`, `Fulltime`, `Full Time`, `Permanent`, `Employee`, `Full-time Employment` — nine
spellings of one value. `normalize_job_type` only guarantees a *string*, never a canonical one.

And the user side is empty: **29 of 33 prod users have no `job_types` preference at all.**
Onboarding asks the question (step 2) and nothing reads the answer (M4). So a five-year engineer
is eligible for 1,841 internships today. Canonicalising this and gating on it is one of the
cheapest real wins available.

## 11.2 The evidence that the current scorer does not work

- **The score does not predict clicks.** Strong 0.38%, Possible 0.41% — flat. By rank: 0.5 -> 0%,
  0.7 -> 0.60%, 1.0 -> 0.46%.
- **`Stretch` is 726 deliveries and zero clicks.**
- **CTR 0.43%**; 22 of 27 users have never clicked.
- **25 of 28 users have no `interest_vector`**, so 40% of the score is silently dropped for 89%
  of users.
- **The rollup is broken** — `job_stats` and `user_stats` both read `clicks: 0` (W14).

The founder's diagnosis is right: it is a **cycle**. Bad matches -> no engagement -> no data ->
no better matches. The architecture has to work from zero, for one person, on day one.

## 11.3 Why I am withdrawing the LinUCB recommendation

The founder was right to be unconvinced. Four concrete problems:

1. **Wrong likelihood.** LinUCB is ridge *regression* on reward with Gaussian noise. A click is
   Bernoulli. The output is not a probability, so it **cannot be thresholded meaningfully** — and
   a calibrated per-user threshold is a hard requirement (11.5).
2. **Memory grows with users.** One model per user: O(users x d²) full, O(users x d) diagonal.
   The requirement is many users on tight resources.
3. **It shares nothing.** A brand-new user has only their prior. Everything the system has
   learned from everyone else is unavailable to them — which is wasteful, and it is not what the
   founder asked for either. The requirement was "one user must not have to WAIT for others", not
   "one user must be isolated from others".
4. **`α` is a tuning knob**, and the founder explicitly wants a system that does not need manual
   tuning.

## 11.4 The architecture: one model, per-user learning inside it

**Online Bayesian logistic regression over hashed features, including user-crossed features,
with Thompson sampling for exploration.**

This is the lineage of Google's FTRL-Proximal ad-CTR system and Microsoft's adPredictor — both
production CTR systems at a scale far beyond ours, both chosen for exactly the constraints we
have. The reason it fits us is not the scale; it is the shape.

### The key idea: personalisation through crossed features, not through separate models

```
features for (user u, job j):

  GLOBAL          category=data_science      seniority=mid      source_tier=ats
                  job_type=fulltime          freshness=2h       employer_tier=unknown
                  loc_match=exact            exp_match=overlap  title_sim=0.82

  PER-USER        u:1234 x category=data_science
  (the crosses)   u:1234 x company=Zerodha
                  u:1234 x location=bangalore
                  u:1234 x seniority=mid
                  u:1234 x source_tier=ats
                  u:1234 x job_type=fulltime
```

One user's clicks update **only their own crossed weights**. So a single active user personalises
their own feed immediately, from click one, with nobody else involved — the founder's
requirement, met exactly.

At the same time the global weights accumulate across everyone, so a **brand-new** user starts
with everything the system already knows rather than from nothing. Per-user LinUCB cannot do
that. This is strictly better on the requirement that motivated it.

### Why Bayesian rather than plain FTRL

Each weight is a Gaussian `(mean, variance)` instead of a single number. That buys two things we
need and would otherwise have to bolt on:

- **Exploration for free.** Sample the weights from the posterior and score with the sample
  (Thompson sampling). Features the model is unsure about vary between samples, so those jobs
  sometimes win — and get shown, and get learned. **This is the founder's "randomness/jitter",
  but it explores what we are uncertain about rather than at random**, and it fades automatically
  as certainty is earned. No `α` to tune, no exploration schedule to maintain.
- **Honest confidence.** "I am fairly sure about your location preference, not yet about company"
  is a real quantity, usable in the UI and in the threshold controller.

Plain FTRL-Proximal has better *sparsity*, but no exploration and no uncertainty. For us
exploration is not optional — without it the model only ever learns about jobs it already
decided to send.

### Cost, measured against our constraints

| | |
|---|---|
| Memory | **fixed by the hash space, not by user count.** 2^18 weights x (mean, variance) x 4 bytes = **2 MB**. 2^20 = 8 MB |
| Score one (user, job) | ~30 non-zero features -> 30 lookups + 30 multiply-adds |
| A 901-job batch x 1,000 users | 900k pairs, as one sparse matrix multiply. Sub-second |
| Update | O(non-zero features) per labelled event |
| Adding the 10,000th user | **zero new memory** — they just start using hash buckets |

That last row is the whole argument. Per-user models grow with users; a hashed shared model does
not.

### What it does NOT do, honestly

- **Hash collisions** conflate unrelated features. At 2^18 buckets with ~50k live features this is
  rare and the noise is tolerated in production systems far larger than ours. Worth knowing, not
  worth avoiding.
- **It is linear.** It cannot learn "remote matters to me *only* for senior roles" unless we add
  that cross explicitly. Adding a handful of hand-chosen crosses covers most of the value; full
  interaction learning needs factorisation machines, which is a later step and needs more data.

## 11.5 Turning clicks into labels — the founder's design, formalised

The founder's proposal is the correct one and it has a well-known name. Joachims et al.'s
**"Click > Skip Above"**: a clicked item is more relevant than an unclicked item the user
*passed over to reach it*. Measured accuracy **80.8%-88.0%**, and it stays accurate even when the
ranking quality is deliberately degraded — which is exactly our situation.

Applied to a chat feed, where messages arrive in time order:

```
session = jobs delivered to one user with no gap longer than SESSION_GAP

if the session contains >= 1 click:
      the user was demonstrably present and looking
      -> unclicked jobs delivered BEFORE a click  = STRONG negatives (they were passed over)
      -> unclicked jobs delivered AFTER the last click = weak, decaying with distance
      -> clicked jobs = positives

if the session contains NO clicks:
      we cannot distinguish "rejected" from "phone in a pocket"
      -> UNLABELLED. Do not train on it at all.
```

This is precisely the founder's "a cluster of all-unclicked means the user was not available".
Treating that cluster as rejection would teach the model nonsense, and it is the single most
common way click-only systems poison themselves.

**The staleness rule, also the founder's, also right.** A job older than ~48 hours produces no
negative even if unclicked. By then the user has reasonably skipped it as stale — other people
have already applied — and their non-click says nothing about fit. This mirrors the 24-hour
delivery window (R3) and the reality of aggregator behaviour.

**Proximity weighting.** An unclicked job delivered two minutes before a click is a much stronger
negative than one delivered four hours before. Weight the negative by temporal distance to the
nearest click.

**Everything above needs one new field:** a `session_id` (or just a reliable delivered-at
timestamp) on each delivery event. We already log `pushed` events with timestamps, so this is
close to free — and it is why M2 below gates everything.

## 11.6 Reputation: build the socket, leave the bulb out

The founder will populate employer reputation later, with better data. The code should be ready
and change nothing until then.

- A single lookup `employer_tier(company) -> "known" | "unknown"`, backed by a collection that is
  **empty today** and returns `"unknown"` for everything.
- `"unknown"` is a **normal feature value the model learns about**, not a special case. If it
  turns out unknown-employer jobs get clicked, the model learns that.
- The mode gates read the tier. With an empty table every mode behaves as though the employer
  filter is off — today's behaviour exactly.
- Populating the collection later switches modes 1-2 on with **no code change**.

One thing worth recording so nobody re-derives it: **posting volume is an ANTI-signal for
reputation.** The top posters on prod are `Endeavoritsolution` (897 jobs), `Jobgether` (184),
`Finitehrconsulting` (130), `Nexthire` (102) — staffing and consulting shells. My earlier
instinct that "many postings = established employer" was backwards.

Separately: the feed already owns a recruiter/staffing name blocklist (`_is_blocked`) that is
used only by the registry probes and **never applied to jobs**. That is free signal sitting
unused, and it is not a reputation *ranking* — it is a "this is not an employer at all" filter.

## 11.7 The modes

Platform + employer + threshold tiers. **No mode caps volume.** Every job clearing the gates and
the threshold is sent.

| mode | platforms | employer | job type | threshold start |
|---|---|---|---|---|
| **1 Precise** | ATS only | known only | must match | highest |
| **2 Strict** | ATS only | not a staffing shell | must match | high |
| **3 Balanced** | ATS + India-native | not a staffing shell | must match | medium |
| **4 Wide** | all | not a staffing shell | soft | low |
| **5 Everything** | all | any | soft | lowest |

Until the reputation table is populated, modes 1 and 2 differ only by what the blocklist removes
— which is honest, and they separate properly the moment data exists.

**The threshold is a starting point, not a fixed value.** Per user, it moves: the model predicts
`p(click)`, and a controller raises the bar when recent engagement is low and lowers it when the
user is clicking a lot. The founder's instinct that a hardcoded 0.50 for everyone is wrong is
correct; the correction is that the threshold should be on a **calibrated probability**, not on a
raw score, or it is just a different arbitrary number per person.

## 11.8 Order of work

| # | Step | Why | Alone? |
|---|---|---|---|
| **M1** | Canonicalise `job_type`; gate on it; ask it properly in onboarding | 1,841 internships are eligible for senior engineers today. Cheapest real win | **Yes** |
| **M2** | Session id + full feature vector on every delivery event; fix the rollup (W14) | **Gates everything.** Without sessions there is no way to tell rejection from absence | **Yes** |
| **M3** | Backfill `interest_vector`; make `ideal_role` capture reliable | 89% of users are missing 40% of their score | **Yes** |
| **M4** | Apply the staffing blocklist to jobs; add the empty `employer_tier` lookup | Free signal; makes the reputation socket exist | **Yes** |
| **M5** | The label builder: sessions -> positives, strong/weak negatives, staleness cutoff | 11.5. Pure offline logic, testable against the 3,703 events we already have | **Yes** |
| **M6** | The model: hashed features, Bayesian logistic, Thompson sampling | 11.4. Shadow-mode first: score everything, change nothing, compare | After M2, M5 |
| **M7** | Five modes + per-mode gates | R2 corrected. Needs onboarding for the question | With M8 |
| **M8** | Onboarding rebuild (R7) | Mode question, job type, the user's own words | With M7 |
| **M9** | 0-100 score, reason chips, badges | After M3 | After M3 |
| **M10** | Calibration + the self-adjusting per-user threshold | Needs M6 plus a few weeks of labels | After M6 |

**M6 ships in shadow mode first.** Score every delivery with both the old scorer and the new
model, log both, change nothing the user sees. After a few weeks, compare which one's high scores
actually got clicked. That is the only honest way to switch, and it costs nothing to run.

## 11.9 How we will know it worked

Baseline: **CTR 0.43%**, 22 of 27 users with zero clicks, score with **no** relationship to
clicking.

| metric | now | target |
|---|---|---|
| Score predicts clicks | flat | monotonic |
| **A single user's CTR over their own first weeks** | n/a | **rising — this is the core requirement** |
| Users with any engagement | 5 of 27 | most active users |
| Calibration error | unmeasurable | predicted vs observed within a few points |
| Model memory | n/a | flat as users grow |

The second row is the real test. If one user's feed measurably improves from their own clicks
alone, we built the right thing. If it only improves once many users are active, we did not.

## 11.10 What I would add with more resources

| Wanted | Why not now | Cost |
|---|---|---|
| **LLM re-rank of the top ~20 per user** | Per-call cost | ~$0.01/user/day. **Still the biggest quality lever available** — an LLM reading the description against the user's own words catches fit no embedding does, and writes an honest "why this job" line |
| **LLM extraction of stack / salary / seniority at ingest** | Per-job cost, once | Would revive the two dead fields on 100% of jobs. Heuristics here are brittle, as the founder said |
| Factorisation machines (learned feature interactions) | Needs more labels | Revisit once M5 is producing thousands of labels a week |
| Paid company data | Subscription | Would fill 11.6 properly rather than by hand |

## 11.11 Open questions

1. **LLM re-rank** (~$0.01/user/day). Worth the running cost? It is the one item that would most
   directly deliver "this fits me" rather than "this passed your filters".
2. **`ideal_role`** — only 1 of 28 users has one, and the semantic feature leans on it. Make it
   required in onboarding?
3. **Session gap.** What counts as one sitting — 2 hours? 4? It decides which non-clicks become
   negatives, so it is worth choosing deliberately rather than defaulting.
4. **Shadow period.** How long before switching to the new model — two weeks, or until a fixed
   number of labels?

---

# PART 12 - MATCHING: THE DECISION, AND THE PARTS THAT CHANGED (2026-08-12)

Supplements PART 11 v3. Written after the founder pushed back on three things: the algorithm
choice, the session-based negatives, and the M1-M5 shorthand.

## 12.1 The algorithm decision: you are being asked to choose too early, and that is my fault

The founder's position is: *"I have heard of Thompson sampling, so I am biased toward it, and I
cannot actually evaluate this. Should I ask someone else?"*

That is the right worry and the honest answer is not "trust me".

**The decision does not need to be made now, and I framed it as though it did.**

Here is the reasoning, and it is checkable without knowing anything about the algorithms:

1. **The model is step 6 of 10.** Steps 1-5 (canonicalise job type, log sessions and features,
   backfill user vectors, apply the staffing blocklist, build the label pipeline) are required
   **no matter which model wins**. None of them become wasted work under any choice.
2. **The evidence says the model is not the bottleneck.** The current scorer has no relationship
   to clicks — but not because a weighted geometric mean is a bad algorithm. It is because 89% of
   users have no interest vector, no location value can cause a rejection, and 1,841 internships
   are eligible for senior engineers. **A great model on these inputs would also fail.**
3. **Therefore: do not pick a model. Pick an interface.** Keep scoring behind one function, build
   the pipeline, and run any candidate in **shadow mode** — scoring every delivery alongside the
   current scorer, changing nothing the user sees. After a few weeks of real clicks, look at which
   score actually predicted them.

That turns an opinion the founder cannot evaluate into a measurement anybody can read.

### How to tell if I am wrong, without knowing the maths

The shadow comparison is the test, and it is falsifiable:

> Bucket the deliveries by each scorer's predicted score. If the new model's high-score bucket
> does not click meaningfully more than its low-score bucket, **it does not ship.**

That is the same test the current scorer already fails (Strong 0.38% vs Possible 0.41%). It costs
nothing to run, and it does not require trusting my judgement or anyone else's.

### Should you ask a third party?

Yes, but not about the model. Any competent person told "we have 16 clicks" will say the same
thing I just did: choosing a ranker now is premature. **The useful thing to have reviewed is the
evaluation and label design** — the parts in 12.5 — because that is where a mistake would be
silent and would poison whatever model comes later.

### If you want a decision anyway

Ranked by risk, not by sophistication:

| Option | Risk | Ceiling |
|---|---|---|
| **A. Fix the inputs; keep the current geomean; add the label pipeline** | Lowest | Probably captures most of the near-term win, because the inputs are what is broken |
| **B. A, then add per-user learning behind the same interface** | Low | High. This is the plan |
| C. Jump straight to a learned model | Higher — you would be training on the same broken inputs | Same as B, later |

**Do A now. It is not a compromise — it is a prerequisite for B, and it is where the evidence
points.** Decide between the learners in a month, with data.

## 12.2 `job_type`: every spelling on prod and dev, and the fix

41 distinct values across both clusters for what should be 4. Full list, counts, and the source
that produces each:

| value | count | from |
|---|---|---|
| `Full-time` | 9,688 | most ATS |
| `Internship` | 3,179 | most ATS |
| `fulltime` | 1,056 | indeed.com |
| `Full time` | 177 | zohorecruit, lever |
| `Contract` | 161 | smartrecruiters, lever, workable |
| `Full-Time` | 148 | breezy.hr, lever |
| `FullTime` | 120 | ashbyhq |
| `Part-time` | 20 | smartrecruiters, lever, workable |
| `Permanent` | 20 | zohorecruit, lever |
| `Full Time` | 19 | lever, zappyhire |
| `Fulltime` | 11 | lever |
| `Employee` | 9 | lever |
| `fulltime, internship` | 8 | indeed |
| `Full Time Employee` | 7 | lever |
| `Full-time Employment` | 6 | lever |
| **`Mid-Senior Level`** | 6 | lever — **this is SENIORITY, not employment type** |
| `parttime, fulltime` | 6 | indeed |
| `internship` | 6 | indeed |
| `Intern` | 4 | smartrecruiters |
| `On-roll` | 4 | lever |
| `EE Full-Time` | 3 | lever |
| `Fixed term` | 3 | lever |
| `Full Time Salaried Employee - FT` | 3 | lever |
| `Part-Time` | 3 | breezy.hr |
| **`Full-Time \| Remote`** | 2 | lever — **type AND work mode in one field** |
| `F - Full Time` | 2 | lever |
| `Apprentice` | 2 | lever |
| `Full Time Reg \| F` | 2 | lever |
| `parttime` | 2 | indeed |
| `Employee: Full Time` | 1 | lever |
| **`Hybrid`** | 1 | lever — **this is WORK MODE, not employment type** |
| `Contingent Worker` | 1 | lever |
| `Contract Full time` | 1 | lever |
| **`Mid Level`** | 1 | lever — **seniority again** |
| `Independent Contractor - C2C` | 1 | lever |
| `Full-time or Part-time` | 1 | lever |
| `Regular Full-Time` | 1 | lever |
| `Employee India` | 1 | lever |
| `Elevate by TISS (Graduate Recruitment)` | 1 | zohorecruit |
| `volunteer, internship` | 1 | indeed |
| `parttime, fulltime, internship` | 1 | indeed |
| `Other` | 1 | linkedin |

Three things this shows beyond the spelling mess:

- **lever.co passes employer free-text straight through.** Almost every one-off is Lever. That is
  the source to normalise hardest.
- **Some values are not employment types at all** — `Mid-Senior Level`, `Mid Level`, `Hybrid`,
  `Full-Time | Remote`. They belong to seniority and work-mode fields, and today they silently
  land in `job_type`.
- **Indeed emits multi-values** (`parttime, fulltime, internship`). The canonical form must be a
  SET, not a single string, or a job open to both gets forced into one.

**The fix.** `job_type` becomes a canonical set drawn from
`{full_time, internship, contract, part_time, apprenticeship}`, plus `unknown` when nothing maps.
`Hybrid` and the seniority values map to `unknown` and are routed to their proper fields (work
mode is already derivable from the location string). The raw string is kept for display.

**Why this is the first thing to do:** 19.8% of prod jobs are internships, 29 of 33 users have no
`job_types` preference, and nothing reads the field anyway (M4 in the audit). Today a five-year
engineer is eligible for **1,841 internships**. It is a one-file change plus an onboarding
question.

## 12.3 What M1-M5 actually mean

The shorthand was unhelpful. In plain terms, in order:

| # | In one sentence | Why it has to be early |
|---|---|---|
| **M1** | **Clean up the job-type field and start using it.** Turn 41 spellings into 4 real values, ask the user which they want, and stop sending internships to senior engineers | Cheapest real quality win. Independent of everything else |
| **M2** | **Record what happened on every delivery.** Which job, to whom, when, what the score was, what features went into it — and fix the broken rollup | **Nothing downstream can work without it.** You cannot learn from clicks you did not record, and you cannot tell "rejected" from "was asleep" without timestamps |
| **M3** | **Give every user a profile vector.** 25 of 28 have none, so 40% of their score is silently missing | The semantic signal is noise until this is done. Training on noise teaches noise |
| **M4** | **Stop treating staffing agencies as employers**, and add the (empty) reputation lookup | Free signal we already own but never apply. Creates the socket for reputation data later |
| **M5** | **Turn click history into training labels.** Decide which non-clicks mean "no" and which mean "the user was asleep" | This is the part that is easy to get wrong and impossible to notice — see 12.5 |

Then: **M6** the model (shadow mode first), **M7** the five modes, **M8** onboarding rebuild,
**M9** the visible score and badges, **M10** calibration and the self-adjusting threshold.

## 12.4 Groq for the LLM work: the founder's numbers, checked

Limits per key: **30 RPM, 14,400 RPD, 6,000 TPM, 500,000 TPD** (llama-3.1-8b-instant).

**Re-ranking per user does not fit, and the binding limit is not the one you would expect.**

A re-rank call is roughly 20 jobs plus the user profile in, a short ranking out — call it
~2,500 tokens.

```
tokens/day per key   500,000 / 2,500  =  200 requests/day     <- the real cap
requests/day limit   14,400                                    (never reached)
tokens/min per key   6,000  / 2,500   =  2.4 requests/min      <- caps you well under 30 RPM
```

So **~200 re-rank calls per key per day**, not thousands. Three keys = 600/day. That covers 28
users comfortably today, but at 1,000 users x a few batches each it needs ~25 keys. It does not
scale with users.

**Extraction at ingest fits, and is the better use anyway.**

```
~900 jobs/day x ~1,350 tokens (description in, structured JSON out) = ~1.2M tokens/day
1.2M / 500k per key  =  3 keys
throughput: 6,000 TPM / 1,350 = ~4.4 jobs/min/key -> 3 keys = ~13/min = ~780/hour
```

Three keys covers today's volume, and the cost scales with **jobs**, not with users — so it stays
flat as the user base grows. The 901-job burst would take ~70 minutes to drain across three keys,
which is fine because extraction is best-effort and off the delivery path (same contract as
embedding: if it is not ready, the job ships without it and the model treats the field as
missing).

**Recommendation: use Groq for extraction at ingest, not for per-user re-ranking.** It revives
`tech_stack` and gives clean seniority and role-family for **every** job and therefore every user,
within the free limits, permanently. Re-ranking stays on the list for when there is budget.

## 12.5 The negatives, redesigned — the founder's rebuttal was right

The founder rejected time-gap sessions with a concrete counter-example, and it breaks the design
as written:

> *"From the morning, even if I see jobs I won't apply. At night, when everything is done, I open
> all the matching ones and apply one by one."*

A 2-4 hour session gap would mark the morning jobs as rejected. They were not — they were
**reviewed later and chosen**. Time gaps are the wrong unit.

### Fix 1: anchor on click bursts, not on time gaps

```
review burst  = clicks from one user close together (~1h)
examined set  = every job delivered to that user BETWEEN the previous burst
                and the LAST click of this burst
```

In the morning/night example: jobs arrive 9am-6pm, the burst happens at 11pm, so the examined set
is the whole day. Jobs clicked = positive. Jobs in that window not clicked = the user saw them
while choosing and passed. That is a real negative, and it arrives at the right moment.

This is Joachims' **"Click > Skip Above"** applied to a time-ordered feed: an item passed over on
the way to a click is genuinely less preferred. Measured accuracy 80.8-88.0%, and it holds up even
when the ranking is bad — which is our case exactly.

### Fix 2: the platform confound — include the confounder as a feature

The founder's second point is the sharper one:

> *"If I see an ATS job and a LinkedIn job, I click the LinkedIn one because it has Easy Apply.
> The ATS one means a long form and a tailored resume."*

So a non-click on an ATS job may mean "too much effort right now", not "bad fit". Attributing it
to fit would teach the model to avoid exactly the high-quality direct-from-company jobs the
product is built around.

**The fix is standard and it is not a hack: put `source_tier` in the model as a feature.** A
regression attributes the platform effect to the platform coefficient, leaving the other features
to learn fit *independently of* platform. That is what controlling for a confounder means.

**And one product guard on top of it.** If the model learns "this user clicks LinkedIn more", it
would start favouring aggregators — fighting the ATS-first intent. So:

> **The MODE decides which platforms are allowed. The MODEL only ranks within them.**

The model never overrides the platform policy; it ranks inside the set the user chose. Clean
separation of a product decision from a learned one.

### Fix 3: never let negatives bury a job type forever

The founder's third worry — that over-penalising means the user never sees that kind of job again
— is a real failure mode. Four guards:

1. **Asymmetric weights.** A click is strong evidence; a non-click is weak. Positive 1.0, strong
   negative ~0.3, weak negative ~0.1. Standard for implicit feedback.
2. **Uncertainty prevents collapse.** With a Bayesian weight, a handful of negatives widens the
   posterior rather than driving the weight to minus infinity.
3. **Exploration guarantees re-exposure.** Anything the model is unsure about periodically gets
   sampled back in. A feature cannot be permanently buried by a bad week.
4. **Labels decay.** Evidence from three months ago should not outweigh last week.

### Fix 4: the cases neither of us listed yet

| edge case | what goes wrong | guard |
|---|---|---|
| A user who **never clicks anything** | Only negatives; the threshold climbs until they get nothing | Hard floor: never stop sending. Below a minimum engagement, fall back to mode defaults and explore |
| A user **absent for a week** | A huge unclicked backlog looks like mass rejection | No burst -> no examined set -> **unlabelled**. Nothing is learned. Already handled by design |
| Jobs delivered **after** the last click of a burst | Probably never seen | Weak negative at most, decaying with distance |
| A job **nobody** clicks, across all users | Not a personal signal — the job or its title is just unattractive | The global (non-crossed) features capture it, which is exactly what they are for |
| The user clicks, then **applies elsewhere** | Invisible to us | Accept it. Clicks are the proxy; do not pretend otherwise |
| **Stale jobs** (>48h) | A non-click means "too late", not "bad fit" | Never generate a negative. The founder's rule, kept |

### The resulting label set

| label | when | weight |
|---|---|---|
| Positive | clicked | 1.0 |
| Strong negative | in the examined set, before the last click of the burst, unclicked | ~0.3 |
| Weak negative | after the last click, or a day-old cluster where the user was demonstrably active later | ~0.1 |
| **Unlabelled** | no burst in the period, user inactive, or job older than 48h at delivery | **not trained on** |

**Validate this before building the model.** The rules can be run against the 3,703 delivery
events and 16 clicks we already have. That will not train anything, but it will show whether the
examined sets look sane — and it is cheap.

## 12.6 `ideal_role`: the founder's checkbox idea, improved

The founder proposes replacing the free-text "ideal role" with a checkbox list of roles, shown
after the user picks categories, with the wording making clear it is a preference and not a hard
filter. **Agreed** — free text has 1-of-28 completion, which is why the semantic signal is dead
for almost everyone.

**One improvement: generate the list from our own job titles, not from an LLM's imagination.**
We hold 9,323 real titles. Clustering them per category gives a list where **every option maps to
jobs that actually exist in the feed**. An invented list will contain roles we never see (the user
picks them and gets nothing) and miss roles we carry a lot of.

Keep free text as an **optional** extra for people who want to be specific. Best of both:
high completion from the checkboxes, nuance from the few who type.

## 12.7 Revised open questions

1. **Do you accept the "do A now, decide the model in a month" framing** in 12.1? That is the
   main thing I want agreement on, because it determines whether the next month is spent building
   pipeline or arguing about algorithms.
2. **Groq for extraction at ingest** (3 keys, fits the free tier permanently) rather than for
   per-user re-ranking (does not scale past ~600 calls/day)? See 12.4.
3. **Session/burst window** — is ~1 hour the right grouping for "one sitting of clicking"? This
   only groups CLICKS now, not deliveries, so it is much less sensitive than the old design.
4. **Role list** — derive from our own job titles (12.6), or would you rather write it by hand for
   the first version?

---

# PART 13 - MATCHING: THE WALKTHROUGH, AND THE FINAL PLAN (2026-08-12)

**Status: awaiting the founder's confirmation on the open questions in 13.8.** Written after the
founder asked for a step-by-step explanation of every M-step, the two LLM jobs (re-ranking vs
extraction), where the model sits in the existing flow, the location edge cases, and the
positives/negatives design. Where PART 13 differs from PART 11/12, PART 13 wins.

## 13.0 What the founder decided in the latest message

| Topic | PART 11/12 said | PART 13 says |
|---|---|---|
| M3 vector backfill | build a backfill | **DROPPED.** The founder will re-message users through the new onboarding later. Plan as if every user has a vector |
| Modes | M7, a step after matching | **Part of the onboarding rebuild.** Modes are not a separate phase |
| Role list | derive from our 9,323 job titles | **Hard-coded, generalized, per-category.** Not AI, not DB-derived. The options must be distinct enough that a combination reveals preference |
| Model | hashed Bayesian logistic first | **Simple model first.** Keep the rule-based base and add a thin per-user learned layer. The Bayesian model stays, as the candidate to shadow-compare later |
| LLM budget | re-rank OR extract | **Extraction at ingest.** Uses the free Groq keys. Re-ranking scales with users, so it is deferred |
| Score display | Strong / Possible / Stretch | **Percentage 0-100.** Labels are gone; reason chips stay |
| Per-user threshold | a controller later (M10) | kept, after a week of real data |

## 13.1 The M-steps, one by one, in the order we build them

### M1 - clean up job type, and start using it (feed + bot)

Prod has **41 spellings of 4 real values**. `job_type` becomes a canonical **set** drawn from
`{full_time, internship, contract, part_time, apprenticeship}`, plus `unknown`.

- Feed: `normalize_job_type` maps every spelling. The canonical value is a SET, because Indeed
  emits multi-values like `fulltime, internship` (a job can be both). The raw string is kept for
  display. Lever's free-text values (Mid-Senior Level, Hybrid, Full-Time | Remote) are not
  employment types at all -> they map to `unknown`; seniority and work-mode routing are separate.
- Bot: the fan-out gates on it. If a user set `job_types`, a job whose canonical set shares
  nothing with the user's set is excluded. If the user has no preference, nothing changes
  (behaviour identical to today).
- Onboarding step 2 (already exists) offers the four real values instead of two.

Why first: 19.8% of prod jobs are internships; a five-year engineer is eligible for 1,841 of
them today; and nothing reads the field at all.

### M2 - record everything about every delivery, fix the rollup (bot)

Each `pushed` event grows a **feature snapshot** alongside the existing job snapshot: canonical
`job_type`, source tier, employer tier (`unknown` today), freshness in hours, the score
components (exp / loc / sem), the mode, and the threshold that was applied. Clicks
(`apply_clicked`) get the same snapshot. Then W14 (the rollup double-count that has recorded
0 of 8 real clicks) is fixed.

Why: later steps must be able to answer "why was this job scored this way for this user" from
the event alone, with no extra joins and no reprocessing - the founder's requirement that the
data serve **any** future model unchanged.

### M3 - DROPPED (the founder re-messages users through the new onboarding later)

### M4 - apply the staffing blocklist, add the empty employer tier (feed + bot)

The feed's `_is_blocked` staffing-shell blocklist is applied to jobs (mark, not silently
clean). `employer_tier(company)` -> `"known" | "unknown"` backed by a collection that is EMPTY
today. `"unknown"` is a normal feature value. Modes 1-2 read the tier, so populating the
collection later switches them on with no code change.

### M5 - the label builder (bot, offline, testable against the 3,703 events we hold)

Turns delivery events into `(features, label, weight)` rows using the burst rules in 13.4.

### M6 - the model, shadow-mode first (bot)

Score every delivery with the current scorer AND the new model; log both; change nothing the
user sees. Compare after labels accumulate. The first candidate is the simple model in 13.3.

### M7 + M8 - the onboarding rebuild, modes inside it (bot)

One rebuild: the mode question is a step in the wizard, the role checklist replaces the
free-text-only ideal role, and the free text stays as an optional extra. See 13.6.

### M9 - the percentage score and reason chips (bot)

0-100 replaces Strong / Possible / Stretch. Honest caveat repeated: until calibration (M10)
the number is a ranking score scaled to 100, not a real probability.

### M10 - calibration after a week of data; then the per-user threshold controller (bot)

Map score -> p(click) against real clicks, then let the threshold move per user with observed
engagement. Nothing before M10 hardcodes a universal 0.50.

## 13.2 The two LLM jobs, plainly: extraction vs re-ranking

One model, two different jobs, with different economics:

**Extraction at ingest (chosen).** Every new job the feed ingests is sent to the LLM ONCE at
ingest time. The LLM reads the description and returns structured fields: canonical job type,
seniority band, tech-stack keywords, salary if the posting states one. That revives
`tech_stack` (0 of 9,323 jobs today) for every job, and therefore for every user, permanently.
Cost: ~900 jobs/day x ~1,350 tokens = ~1.2M tokens/day = **3 free keys**. It scales with JOBS,
not users, so it stays flat as the user base grows. This is the same Groq pool the feed already
uses for RSS enrichment.

**Re-ranking (deferred).** For one user, take the day's top ~20 matched jobs, send them plus
the user profile to the LLM. The LLM reads each description against the user's own words,
reorders, and writes an honest "this fits you because..." line. That is the strongest quality
lever available - but it costs one call per user per batch: ~2,500 tokens/call, ~200 calls/day
per key, so ~25 keys at 1,000 users. It scales with USERS. Not affordable on the free tier;
kept on the list for when there is budget.

## 13.3 Where the model stands in the flow (it replaces ONE step, not the system)

The bot flow today:

```
1. feed POSTs the job                      (api/job-alert)
2. retrieve: users subscribed to category
3. source-bar gate                         (onboarding answer)
4. semantic scores: one matrix multiply
5. calculate_match_score: geomean          <- exp 0.35 / loc 0.25 / sem 0.40
6. relevance floor: total >= 0.50
7. sort by score, dedup via fingerprints
8. outbox -> sender loop -> Telegram
9. on success: fingerprint + `pushed` event; a link tap -> `apply_clicked` event
```

**The model replaces step 5 only - the scoring function.** Steps 1-4 and 6-9 stay exactly as
they are. This is the "pick an interface, not a model" decision from 12.1: one function,
several implementations behind it. Shadow mode runs two implementations side by side and logs
both scores; the user sees nothing change.

Learning lives inside step 5: the model keeps, per user, a small set of weights on features the
user has clicked (and passed over). Every click moves only that user's weights, so one active
user personalises their own feed from click one.

**The simple model (v0):** keep the geomean as the deterministic base (experience, location,
semantic + the new features from M1/M2: job_type, source tier, employer tier, freshness).
On top of it, a per-user taste profile: a table of `(feature, value) -> multiplier`, e.g.
`("company","Zerodha") -> 1.25`, `("location","hyderabad") -> 1.1`. Update rule on labels:
click -> nudge matched multipliers up; strong negative -> nudge down by 0.3x; weak -> 0.1x.
Memory: O(users x features they touched), tiny at any size we can reach. Plus a small,
logged **exploration** slot (about 1-2 jobs per user per day below the threshold) so a user can
show they want broader matches - the founder's jitter, principled and recorded.

The hashed Bayesian logistic with Thompson sampling from 11.4 is the SAME interface, done
properly (shared global weights + user crosses + uncertainty). It is the second candidate for
the shadow comparison, once labels exist. Nothing about the data or the pipeline changes when
it is added.

## 13.4 Location edge cases (the Secunderabad example, and what to do)

Today: normalize -> canonical city -> substring containment. "Secunderabad" is not in the
8-city map, so it stays `secunderabad`; a Hyderabad user scores it **0.4 ("a real other
city")**, although it is the same metro. The same class of problem hits experience (titles
written as "3+" vs bands) and job titles.

Answer in two layers, matching the model architecture:

1. **Deterministic layer (M1-adjacent):** expand the alias map: secundrabad/securityabad/
   gachibowli/hitech city -> hyderabad; powai/andheri/navi mumbai -> mumbai; gurugram ->
   gurgaon; and so on. City aliases are a handful of curations, not a model problem.
2. **Learned layer:** each (user, job) pair becomes features like `loc_match=alias`,
   `exp_match=overlap`, `title_family=backend-python`. The user's weights on those features
   move with their clicks. So "would this person actually take a gachibowli job" is answered
   by their own behaviour over time, on top of the map.

The honest limit to repeat: no algorithm knows a user's appetite for a city they never listed
until it offers one and watches. That is exactly what the small exploration slot in 13.3 is
for.

## 13.5 The positives and negatives design - full understanding, for confirmation

**Positive.** A clicked job (`apply_clicked`). Weight 1.0. Clicking proves something in the
title, company, experience or location hooked the user; the click is the whole signal we
trust, and application (or not) is invisible to us.

**The click burst.** Clicks from one user grouped by closeness in time (default window: ~1
hour). The burst is the proof that the user was PRESENT and LOOKING at that moment. The
founder's morning/night example is why we anchor on bursts, not time gaps: jobs arrive 9am-
6pm, the user clicks them all at 11pm. A time-gap session would wrongly call the morning
"rejected". A burst does not - it only says "at 11pm this user was actively reviewing".

**The examined set.** For a given burst: every job delivered to that user between the previous
burst and the LAST click of this burst. While reviewing, the user chose among exactly these
jobs. Clicked ones = positive; unclicked ones in this window were passed over = genuine
negatives. This is Joachims' Click > Skip Above (80.8-88.0% accurate, holds even when the
ranking is bad - our situation).

**The four labels.**

| label | when | weight |
|---|---|---|
| Positive | clicked | 1.0 |
| Strong negative | in the examined set, delivered before the last click of the burst, unclicked | ~0.3 |
| Weak negative | delivered after the last click of the burst (probably never seen), or a day-old cluster where the user was demonstrably active later | ~0.1 |
| Unlabelled | no burst in the period at all (all-unclicked = absent, not rejected), or the job was older than ~48h at delivery (stale: others already applied, the non-click says nothing) | not trained on |

**The platform confound (the founder's ATS-vs-LinkedIn point).** A non-click on an ATS job may
mean "long form, not now", not "bad fit". Fix: `source_tier` is a feature of the model, so the
regression attributes the platform effect to the platform coefficient and everything else
learns fit independently. Plus the product guard: **the MODE decides which platforms are
allowed; the MODEL only ranks within them.**

**Guards against burying a job type forever** (the founder's third worry): asymmetric weights
(click 1.0 / strong negative 0.3 / weak 0.1), Bayesian uncertainty so a bad week widens
rather than collapses a weight, exploration re-exposes anything uncertain, and label decay
(old evidence weighs less).

**Understood edge cases:** a user who never clicks -> only negatives would appear, so a hard
floor: below minimum engagement the system falls back to mode defaults and explores; a user
absent a week -> no burst -> unlabelled, nothing learned; jobs delivered after the last click
-> weak negative at most; a job nobody clicks anywhere -> the global (non-crossed) features
carry it, which is their job; the user clicks then applies elsewhere -> invisible, accepted,
clicks are the proxy.

**The burst window question answered:** the window (1 hour default) decides which clicks form
one sitting. It only groups CLICKS, never deliveries, so it is far less sensitive to time gaps
than the old session design. Its real effect: with a 1-hour window, two review sittings 90
minutes apart become two bursts, and deliveries between them fall into the first examined set.

## 13.6 The onboarding rebuild: modes inside it, role checklist, ideal role

Current wizard: categories -> job type -> locations -> experience -> quality bar -> volume ->
finish. New wizard:

```
categories -> job type -> locations -> experience -> MODE -> role checklist
(per selected category) -> optional free text -> finish
```

The MODE step replaces the quality-bar and volume steps (both are the same axis the mode
expresses: how broadly to cast). A plain-language card for each mode, the dial idea made
explicit in the wizard itself:

| mode | platforms | employer | job type | threshold start |
|---|---|---|---|---|
| 1 Precise | ATS only | known only | must match | highest |
| 2 Strict | ATS only | not a staffing shell | must match | high |
| 3 Balanced | ATS + India-native | not a staffing shell | must match | medium |
| 4 Wide | all | not a staffing shell | soft | low |
| 5 Everything | all | any | soft | lowest |

No mode caps volume: every job clearing its gates and its threshold is sent. The thresholds
start at these values and move per user after M10.

**The role checklist (hard-coded, per category).** A static table `category -> [roles]` with
the founder's rules: generalized names, but distinct enough that choosing a combination means
something - "Backend (Python)" and "Backend (Java/Spring)" are different choices; "Backend
Developer" and "Backend Engineer" are the same choice twice and must not both appear. Multi-
category users see the checklist per category, one group at a time, in the order they selected
the categories. Free text stays as an optional final refinement. Selected roles seed the
user's taste-profile multipliers as a prior (the "profile before first click" that makes the
single-user requirement work from day one).

## 13.7 The percentage score

0-100 replaces the three labels (M9). The floor semantics stay: whatever the mode's threshold
means, the card shows the number and the reason chips (exp / loc / sem breakdown already
exists in `add_match_footer`). Calibration after a week of data turns the number into a
probability; until then it is an honest ranking score, and the shadow comparison (12.1's
bucket test) is how we know it ranks correctly before we trust it as a percentage.

## 13.8 Open questions (the only things left before building starts)

1. **The labels in 13.5** - is the understanding exactly right, including the four weights and
   the burst window (1 hour)?
2. **Modes replacing quality bar + volume in the wizard** - agree? (Both current steps express
   "how broad", which is what the mode is.)
3. **job_type gate** - hard (excluded entirely when the user's set is set and doesn't overlap)
   or soft (score penalty)? PART 12 said hard; the founder's "must match" column in 11.7 says
   hard.
4. **The simple model in 13.3** - geomean base + per-user taste multipliers + ~1-2
   exploration jobs/day, logged. Agree this ships as v0?
5. **Start with M1** (job_type canonicalisation + the onboarding step it feeds)?

---

# PART 14 - THE FOUNDER''S CORRECTIONS, ANSWERED; M1 SHIPPED (2026-08-12)

**Status: all 13.8 questions answered, M1 implemented and tested in both repos.** This part
supersedes the parts of PART 13 it contradicts.

## 14.1 The labels - final values: 1 / 0.3 / 0.1 / 0

The founder proposed a cleaner scale and asked for reasoning if 0.3 is better than 0.2.

**Decision: Positive 1.0, strong negative 0.3, weak negative 0.1, unlabelled 0.**

- A strong negative means "reviewed and passed over" - but the examined-set rule is only
  80.8-88.0% accurate (Joachims), so it is *probably* right, not *certain*. A heavy weight
  would overstate a label that is itself probabilistic.
- 0.3 keeps a 3x margin above the weak negative (0.1), which is the "probably never saw it"
  class. That margin is worth more than the exact value, because the ordering is the signal.
- The asymmetry is the point: positives dominate (1.0 vs 0.3), so a job type is never buried
  by a run of no-clicks. That is the founder''s "don''t stop showing me" requirement encoded
  in the weights.
- 0.2 would work too and nothing about the design depends on the difference: the values are
  a config knob, and M5 validates them against the 3,703 delivery events before the model
  ships.

## 14.2 The flow, clarified (the PART 13 flow was today''s live code, not the new one)

The founder read the step list in 13.3 as the new design and asked what each piece was.
Correction: that list is what the bot does TODAY. The M-steps replace parts of it. The four
doubts, answered:

**Source-bar gate (step 3).** Onboarding step 5 stores `source_bar`. The config maps it to a
platform tier set (`verified` -> ATS only, `trusted` -> ATS + India-native, `all` -> also
aggregators). A job''s source maps to a tier; if the job''s tier is not in the user''s set,
the job never reaches scoring. Plain yes/no pre-filter - not part of scoring, and untouched
by the model plan.

**Semantic matrix vs calculate_match_score (steps 4-5).** Two different things. The semantic
matrix is the fast engine for ONE input: it computes semantic similarity for ALL eligible
users in one matrix multiply (27.5s -> ~11ms at 1,000 users / 901 jobs). `calculate_match_score`
is the BLENDER: it combines the three signals (experience 0.35 / location 0.25 / semantic
0.40, weighted geometric mean) into the final score. The model plan replaces only the
blender. The matrix stays.

**The 0.50 floor (step 6).** That hardcoded floor is exactly the thing the founder
challenged, and the plan replaces it - but in layers: the mode''s threshold (M7), the
per-user adaptive threshold after calibration (M10), and exploration slots that BYPASS the
threshold (the jitter, logged). Only one safety floor remains: the never-clicking user''s
protector, so a per-user threshold can never climb to infinity and starve someone.

**Sort and dedup (steps 7-9).** Both stay, and they are not the feed''s dedup. The
per-user delivery exclusion answers "has THIS user already received THIS job". (Note: the
fingerprint mechanism was deleted 2026-08-12 — the 45-day TTL had already been cut to the
48h `PER_USER_DEDUP_TTL_HOURS` on 2026-08-11, and it is now gone entirely: both exclusions
read the `pushed` delivery events, see 14.7.) It
protects against restart recovery racing live delivery, re-posted jobs, and retry sweeps.
The sort orders the queue best-first - the sender delivers sequentially, so under volume
the best match goes out first; instant cards use the same ordering.

## 14.3 LLM work: both jobs deferred, nothing depends on them

**No LLM re-ranking. No Groq extraction at ingest.** The four hardened adapters already
fetch everything M1-M10 uses: title, company, location, category, experience (via
heuristics). `tech_stack` (0 of 9,323 jobs) and `salary` stay dead fields - the plan does
not read them anywhere. Consequence, already honored in 13.6: the onboarding role checklist
must NOT be stack-named (no Python/Java tags in the options). The checklist uses other,
distinct, hard-coded options. Groq stays available for when budget exists; nothing in M1-M10
waits on it.

## 14.4 The job-type gate: hard, and ONE-WAY - supersedes 13.1

PART 13.1 said: "a job whose canonical set shares nothing with the user''s set is excluded."
That is two-way, and the founder''s rule is not:

> "An intern can get a fresher job, but a fresher or experienced person cannot get an intern."

**Shipped semantics (M1):**

- Student-aimed types `{internship, apprenticeship}` require explicit opt-in: the user''s
  `job_types` preference must contain the student type, or the job is excluded.
- Non-student types (`full_time`, `contract`, `part_time`, `unknown`) are NEVER blocked.
  A user who opted into internship still receives full-time fresher roles. A user with no
  preference at all keeps today''s behaviour (everything allowed).
- An unclassifiable job (`unknown`) never blocks - fail-open, same spirit as the
  missing-data-neutral rule in scoring.

The experience guard gets the same one-way correction (founder''s rule, quoted): a 4-5 year
person can take 2-3 year roles, and a 2-3 year person can take 4-5 year roles - only the
initial levels are bottom-locked. Shipped: the 1-2 year bucket no longer floors against
4+ year roles; the fresher bucket (0-1 years) keeps its floor against 2+ year roles.

## 14.5 The simple model: ships ALONE - no shadow period

The founder asked me to choose between "the simple model shape" and "the existing matching
logic". Decision: **the simple model, alone. No dual-scorer shadow mode.**

- The existing scorer has zero adaptation mechanism; the simple model IS the existing
  scorer (the geomean is its deterministic base) plus a thin per-user learning layer on top.
- Weights start at 1.0 and move slowly. Risk is low: a bad week moves one user''s
  multipliers, never the system, and multipliers are reversible.
- The falsifiable bucket test needs no shadow period: it runs on shipped logs (the
  high-score bucket must click meaningfully more than the low-score bucket, or the model
  does not ship). Both scores are logged from day one, so the comparison exists anyway.

## 14.6 M1 - shipped, both repos, tests green

Scope locked to what the founder confirmed, plus no onboarding changes (rebuild is M8).

Feed (`uv run pytest -q`: 2045 passed):
- `src/pipeline/normalize.py` - `canonical_job_types(raw_type, title)`: all 41 prod
  spellings -> a sorted canonical set from `{full_time, internship, contract, part_time,
  apprenticeship}` + `unknown`; the display string path is unchanged. Also fixed the
  pre-existing `internship` plural bug in the title-intern pattern (`(?:ship|s)?` ->
  `(?:ship|s)*`).
- `src/database/schemas.py` - `JobSchema.job_types: List[str]`.
- `src/pipeline/pipeline.py`, `src/pipeline/enrich_detail.py` - both write `job_types`.
- `src/delivery/bot_client.py` - payload carries `job_types`.
- `tests/unit/pipeline/test_jobtype_contract.py` - the 41-spelling contract table, mirrored
  in the bot. `test_normalize.py` extended.

Bot (`./.venv/Scripts/python.exe -m pytest -q`: 412 passed):
- NEW `common/jobtype_utils.py` - mirror classification, `job_canonical_types(job_data)`
  (payload list first, display-string fallback for old rows), `job_type_allowed(...)` with
  the one-way semantics above.
- `telegram_service/broadcaster.py` - the gate runs in BOTH the live fan-out and
  `recover_outbox`, before any vector work; `database/db.py` `get_instant_matches` - instant
  cards get the same gate.
- `telegram_service/scoring/soft_scorer.py` - the 1-2yr upward guard removed, fresher
  bottom-lock kept (14.4).
- New tests: `test_jobtype_contract.py` (41-spelling mirror), `test_jobtype_gate.py`
  (one-way: non-student never blocked, student opt-in, unknown fail-open, no-preference
  = today), `test_soft_scorer.py` guard bounds.

One documented deviation from PART 13: `Full-Time | Remote` maps to `{full_time}`, not
`unknown` - the work-mode half ("Remote") is discarded and the employment-type half is
kept. `Full-Time | Remote` is the only value with a parseable type present, and keeping
`full_time` avoids silently downgrading a genuinely full-time job to "unknown".

M2 (delivery event feature snapshots + rollup fix) is next, unchanged in scope.

## 14.7 Per-user dedup (bot): fingerprint store deleted 2026-08-12

Founder: "for dedup the TTL has changed to 48hrs and not 45-days, and anyhow we have seen jobs
logic at feed side, so dedup here is unnecessary, so removing it is the best choice". Done.

Facts established before the change:

- The fingerprint TTL was ALREADY 48h, not 45 days: PER_USER_DEDUP_TTL_HOURS moved 45d -> 48h
  on 2026-08-11 (PART 9.6). Docs and AGENTS.md were stale at 45-day. Founder correct.
- The hourly cap (8) and daily cap (20) had already been deleted on 2026-08-11 (R1). The
  fingerprint's only remaining consumers were: (1) outbox rebuild (restart recovery), (2) the
  live send-path exclusion, (3) the record-on-success write. No caps remained.
- Feed seen_jobs is CORPUS-level: a repeated dedup_key is dropped inside LEDGER_GAP_DAYS
  (21) and deliberately re-delivered after it (new hiring cycle). It can never answer "has THIS
  user already received THIS job" - so per-user state still needs SOME record.

What was removed (bot repo): delivered_fingerprints collection + its TTL index + the
ecord_deliveries / ilter_deliverable_users / ilter_already_delivered /
get_delivered_keys methods + the PER_USER_DEDUP_TTL_HOURS / PER_USER_HOURLY_CAP config
knobs + the fingerprint tests + stale doc claims (AGENTS.md, delivery-and-anti-spam.md,
data-model.md).

What replaced it: the pushed delivery events (already logged on success only, 10-day TTL)
are now also the delivery ledger - one record, three uses (analytics, ranker, dedup).

- Live send path: ilter_already_pushed(user_ids, job_id, since) - no pushed event for this
  job in the window, fails open, keyless jobs (no id) skip the exclusion.
- Outbox rebuild: get_pushed_pairs(since) replaces the fingerprint read; fails CLOSED (an
  empty set would re-send the last 24h to everyone).
- roadcaster._after_send now receives the job doc from the sender (fixes a latent hole: the
  old code re-read the outbox entry, already released for the last user, so job_id was
  sometimes None in the event).

220 tests added/changed; bot suite: 410 passed. This does not change M2's scope (event feature
snapshots feed the same ledger).

### 14.8 M2 SHIPPED 2026-08-12 (recording the deliveries, rollup fixed)

Implemented and green (bot suite 435 passed; feed delivery tests 31 passed). What changed:

- **Feature snapshot on every pushed event** (roadcaster._feature_snapshot): canonical
  job_types (M1 set), source_tier, employer_tier = `"unknown"` (placeholder until M4),
  reshness_hours (from the feed's published_time, clamped >= 0, None when missing), the
  score components total/exp/loc/sem, mode = `"default"` (placeholder until M7), and the
  	hreshold applied (Config.MATCH_RELEVANCE_FLOOR today). The label builder (M5) needs no
  joins and no reprocessing.
- **pply_clicked inherits the snapshot**: the /c/{token} redirect copies job + features from
  the latest pushed event for that (user, job); absent when the pushed event is TTL-pruned or
  the job had no id (fail open).
- **Feed payload now carries published_time** (bot_client.py) so freshness works on the live
  path, not just recovery.
- **Outbox queue keeps the full score** (label, total, exp, loc, sem) instead of the trimmed
  (label, sem, total); the sender's on_sent hook receives the score.
- **W14 rollup fixed**: ollup_delivery_events is now CHECKPOINTED via ollup_meta
  ({_id: "rollup", last_ts}); the window query is strict `>` so boundary events are not
  re-counted; the first run absorbs the whole 10-day TTL window once. The old rollup re-read a
  fixed 1-day window every daily run and counted every event ~10x (0 of 8 real clicks ever
  landed in the counters).
- Tests: tests/unit/test_feature_snapshot.py (new), test_click_endpoint.py (new),
  test_delivery_events.py (checkpointed-rollup class), test_outbox.py signature updates;
  docs/click-tracking-and-analytics.md + docs/data-model.md updated. Uncommitted on bot branch
  fix/matching-and-delivery (feeds published_time change on feed branch fix/feed-quality-audit).

M3 (re-messaging through new onboarding) stays dropped. M4 (staffing blocklist on jobs +
employer_tier collection) is next.

### 14.9 M4 SHIPPED 2026-08-12 - the reputation sockets exist (but are empty)

**Feed (mark, not silently clean).** The staffing-shell blocklist (categorize._is_blocked)
is now APPLIED to jobs as a mark:

- JobSchema gains `staffing_shell: bool` (false default) - see PART 13 M4.
- pipeline.to_schema sets it from raw.company: `staffing_shell=_is_blocked(raw.company)`.
- The job is NOT dropped and NOT cleaned - it ingests and delivers as before; the mark is
  data, and modes read it later (PART 11.7: mode 2 = "not staffing shell").
- bot_client.job_payload carries it (`staffing_shell`) so the bot can see it without a
  Mongo read.
- The mark is stable: enrichment never rewrites company.

**Bot (empty employer tier).** `common/employer_tier.py`: `employer_key` (casefold key) +
`employer_tier(company, stored)` -> `known | unknown`; missing company, empty/invalid
stored value -> `unknown` (never a fabricated known). `Database.get_employer_tier` reads
the `employer_tiers` collection - EMPTY by design, keyed by normalized company, storing
`{_id, tier}`; miss/error -> None. `_feature_snapshot` now resolves the M2 placeholder
through the real lookup (`_after_send` fetches the stored tier per send). 'unknown' is a
NORMAL feature value, and modes 1-2 read this tier (PART 11.7: mode 1 = employer known), so
populating the collection later flips them on with no code change.

Tests: feed tests/unit/pipeline/test_staffing_mark.py (new; marked-not-dropped, clean/None
companies, ingest survival) + test_delivery.py payload assert; bot tests/unit/
test_employer_tier.py (new; key normalization, stored-tier passthrough, empty-collection
None, invalid stored -> unknown, fail-toward-None on DB error) + test_feature_snapshot.py
(stored tier passes through; invalid falls back). Suites: feed 2049 passed, bot 448 passed.
Docs: data-model.md (new `employer_tiers` section), click-tracking-and-analytics.md.
Uncommitted on feed branch fix/feed-quality-audit + bot branch fix/matching-and-delivery.

M5 (the label builder, tested against the 3,703 events) is next.
---

## 14.10 M5 SHIPPED (2026-08-12): the label builder

**Files (bot branch `fix/matching-and-delivery`):**

- `common/label_builder.py` (new): the pure, clock-free builder. Constants
  `BURST_GAP_HOURS=1.0`, `STALE_HOURS=48.0`, `STRONG_LOOKBACK_HOURS=24.0`,
  `WEIGHTS = {positive: 1.0, strong_negative: 0.3, weak_negative: 0.1, unlabelled: 0.0}`
  (14.1's final scale, incl. the 0.3-vs-0.2 reasoning).
  `build_labels(push_events, click_events)` → rows `{user_id, job_id, ts, features,
  label, weight}`, one per pushed event with a timestamp, sorted by (user_id, ts, job_id).
- `tools/build_training_rows.py` (new, dir created): offline runner — read-only
  `delivery_events` query (`--days` window), JSONL rows to stdout/`--out`, label-count
  summary on stderr, exit 2 on connection failure. This is the tool that validates the
  design against the 3,703 real events before M6 trains.

**Decisions implemented (all faithful to 13.5 + 14.1):**

- Burst = a user's clicks merged while consecutive gaps stay ≤ 1h (transitive: three
  clicks 40min apart are ONE sitting even when it spans 80 minutes; 90-minute sittings
  split — exactly the 13.5 example).
- Examined set = (previous burst's last click, this burst's last click], with the FIRST
  burst's lower bound INCLUSIVE at the user's first event ts (a push that is the first
  event IS in front of the user during the burst — Joachims needs it to be a strong
  negative, not a tail weak).
- Day-old cluster (13.5's weak-negative source 2): examined-set items older than
  `STRONG_LOOKBACK_HOURS` (24h) before the burst's last click degrade strong → weak.
- Staleness: `features.freshness_hours > 48` → unlabelled, never a negative; a CLICKED
  stale job stays positive (the click is the proof). Missing features (pre-M2 events)
  = unknown freshness = never stale → burst logic still applies.
- Tail: deliveries after the final burst's last click = weak negative (probably never
  seen), bounded above by the staleness rule.
- Zero-click users: every row unlabelled (weight 0 — "absent, not rejected"), emitted
  so M6 can keep or drop them explicitly.
- Timestamps: naive datetimes treated as UTC (same convention as the broadcaster);
  events with unusable ts are skipped for positioning, but a ts-less CLICK still marks
  its job positive (interest proven, just not anchorable).

**Tests:** `tests/unit/test_label_builder.py` (24 tests: weights + knob defaults,
positives incl. click-before-push and stale-clicked, examined-set boundaries incl. the
first-push and between-bursts cases, burst splitting at exactly 1h vs 1h+1s, chained
short gaps one burst, staleness + missing-freshness, day-old degradation at 23h vs 30h,
the tail, never-clicking user all-unlabelled, per-user independence, ts-less clicks,
naive-UTC, deterministic ordering, features passthrough). Suite: 472 passed (448 + 24).

**Docs:** click-tracking-and-analytics.md gained "The label builder (M5)" section
(label table, runner usage); AGENTS.md map row updated.

Uncommitted. M6 (the model, shadow-mode first; simple model v0 per 13.3 + 14.5) is next.

---

# PART 15 — the M1-M6 deep audit and its 12 fixes (2026-08-13)

**Context.** A `/deep-audit` pass over everything shipped in M1-M6 (plus edge cases with
missing/changing job data, and the question "does the end user actually get better jobs")
found 12 verified findings. The headline: **M6 was roughly 40% implemented and completely
unwired** — the M6 signal functions existed but had zero callers, the taste layer was imported
but never applied, no config knobs existed, and an in-session "PART 15: M6 shipped"
announcement was premature (the plan file never actually received it). Everything the audit
said was missing shipped in THIS pass; PART 15 below is the corrected record.

## The 12 findings, fixed one by one

1. **M6 never shipped** → completed now (design per 13.3 + 14.5, unchanging): the base is a
   7-signal weighted geomean (exp 0.31 / loc 0.22 / sem 0.35 / job_type, source, employer,
   freshness 0.03 each, normalized over ACTIVE weights when the semantic signal is missing);
   the per-user taste layer (common/taste_profile.py: `taste_keys`, `taste_multiplier`,
   `update_multiplier`, `apply_rows`) multiplies the total; job signals are computed ONCE per
   job by the broadcaster (`_job_signals`) and passed as `job_signals`; exploration (~2
   below-floor jobs per user per day, `EXPLORE_PER_DAY`) is logged (`score['explored']` →
   `features.explored` in the pushed event, `db.count_explored_today`); `tools/apply_labels.py`
   applies label rows to `telegram_users.taste_profile`; outbox trim carries taste+explored.
2. **Startup import crash** → `common/taste_profile.py` used a relative import beyond
   top-level; fixed to absolute; `Optional` import added in soft_scorer; all modules verified
   importable.
3. **Taste module would crash on first use** → `Config.TASTE_ALPHA` (0.05) / `TASTE_MULT_MIN`
   (0.5) / `TASTE_MULT_MAX` (2.0) added (the `.env` MATCH_W_* pin lines were deleted — the
   frozen 0.31/0.22/0.35 defaults had never applied locally).
4. **Training-row tool dropped the job snapshot** → pushed projection now includes `job`, rows
   carry `job`, and `apply_rows` SKIPS job-less rows (pre-M2 events) instead of fabricating the
   degenerate `job_type|full_time` + `source_tier|native` keys for every row.
5. **Unknown-age sends never unlabelled** → **NO CHANGE.** Founder: the feed will carry a real
   publish date for every fetched job, so keep the deliberate burst-labelling for the
   pre-M2/un-dated tail.
6. **Recovery lost job_types + published_time** → `get_recoverable_jobs` projection now
   includes both (the gate re-filters and freshness re-signals on the recovery path).
7. **Internship gate blind after restart** → `get_active_users` projection includes `job_types`.
8. **Instant cards (onboarding) were unguarded, untracked, and double-delivering** → FULL
   ALIGNMENT (founder choice): cards now ride the same guarded, scored path as live alerts —
   source-bar gate + one-way job-type gate + M6 rank (floor + logged exploration) + honest
   match label + `/c/` click token + the pushed-event ledger (a card job can never double-
   deliver from the live feed; a card tap becomes a training signal). Fallback text when
   nothing passes the guards.
9. **Discord freshers-channel leak + endpoint coupling** → `preparse_job_experience` now runs
   before the early returns (the no-subscribers bail no longer leaves exp at 0.0 and lets a
   senior role into the freshers-only channel); the single `/api/v1/job-alert` endpoint got
   separate try blocks like the batch handler (Telegram failure → 500, Discord best-effort).
10. **Feed marked failed-in-batch jobs delivered** → cross-repo contract fix (founder choice):
    the bot's batch response now returns `failed_ids`; the feed flips `delivered=True` only for
    accepted ids; rejected jobs stay undelivered and the retry sweep re-sends them. Old bot
    builds (no `failed_ids`) keep the whole batch accepted. docs/delivery.md contract updated.
11. **Rollup stalled the event loop + crash-window double count** → (founder choice) the daily
    rollup runs via `asyncio.to_thread`, and the checkpoint is written FIRST (crash →
    skipped window = undercount, the safer direction for analytics, vs the old fold-then-mark
    order's additive double count).
12. **Half-onboarded users got recovery bursts** → `get_active_users` now requires
    `preferences_set: True`, matching the live path's activation wall.

**Tests:** bot suite 511 passed (new: test_taste_profile.py, test_exploration.py,
test_instant_cards.py, TestBaseSignals/TestTasteLayer, snapshot explored/taste, outbox trim,
recovery exploration pair); feed suite 2049 passed; `graphify update .` run after the feed
pusher change.

**Docs:** feed docs/delivery.md (payload fields incl. M1/M2/M4 additions, batch response
contract, anti-spam split rewritten for the pushed-event ledger); bot docs updated throughout
the M-steps.

M7 (the five modes + per-mode gates) is next — the mode table in 11.7 already defines it.
