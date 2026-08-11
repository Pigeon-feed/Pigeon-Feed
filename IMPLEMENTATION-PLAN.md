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

**v2, 2026-08-12.** v1 was written the same week and was wrong in four ways; the founder
corrected it. 11.1 records exactly what changed, because the
corrections change the architecture rather than the wording. The corrections are recorded in 11.1 because they change the architecture, not
just the wording.

## 11.0 The product goal, in the founder's terms

A job seeker today opens LinkedIn, then Naukri, then three more. Each one: log in, set filters,
scroll an endless list, read title / company / experience / tags / skills, decide, move on.
Half an hour per platform, **two to three hours to cover them all**, repeated daily.

Pigeon exists to delete that. The user looks at their feed and thinks *"this one fits, I'll
apply"* — no scrolling, no filtering, no second search. **The feed is the shortlist.**

That is the frame for everything below. It is not "send fewer jobs". It is "send only what they
want, so there is nothing to scroll past".

## 11.1 What v1 got wrong

| # | v1 said | Correct |
|---|---|---|
| 1 | 8-9 of 10 is unreachable; redefine "10 delivered" as a small hand-picked set | **Do not redefine it.** If we only send what the user actually wants, the click rate follows. The lever is FIT, not volume. v1 confused a precision target with a volume cap |
| 2 | The modes are volume tiers (3-6/day, 15-30/day, everything) | **The modes are PLATFORM + REPUTATION + THRESHOLD tiers.** No job is ever stopped for being the Nth of the day. Perfect = ATS and well-known employers, with role, location and experience all really matching. Broader = every platform, still decent employers. Loose = everything |
| 3 | Add thumbs up/down to every card | **Rejected, and rightly.** The whole product is about removing friction; adding two buttons to every message adds it back. **The click IS the signal** — if the title, company, experience or location made them open it, something fit. Use that |
| 4 | We cannot learn until we have population data | **Wrong, and it is the most important correction.** A single active user must benefit from their own behaviour immediately, without waiting for anyone else. The whole plan changes shape because of this |

**One more thing v1 assumed and this pass disproved:** it proposed a "tech stack overlap" signal
and a "salary disclosed" badge. Measured on prod: **`tech_stack_must_have` is populated on 0 of
9,323 jobs, and `salary_range` on 0 of 9,323.** Both features are dead on arrival. See 11.7.

## 11.2 What stays from v1, because it was measured

These are facts, not opinions, and they still hold:

- **The current score does not predict clicks.** Strong 0.38%, Possible 0.41% — flat. By rank:
  0.5 -> 0%, 0.7 -> 0.60%, 1.0 -> 0.46%.
- **`Stretch` is 726 deliveries and zero clicks.**
- **Overall CTR 0.43%**, 22 of 27 users have never clicked.
- **The rollup is broken**: `job_stats` and `user_stats` both read `clicks: 0` despite 16 real
  clicks in `delivery_events` (W14).
- **25 of 28 active users have no `interest_vector`**, so 40% of the score is silently dropped
  for 89% of users.

The founder's diagnosis of *why* is right and matters: it is a **cycle**. Bad matches -> nobody
engages -> no data -> no better matches. The way out is not to wait for the cycle to break
itself, it is to build something that works from zero.

## 11.3 The core requirement: one user, learning from themselves

**Requirement.** If exactly one person uses Pigeon, that person's feed must get better from
their own clicks. No waiting for a population. No shared model to train.

This rules out collaborative filtering and matrix factorisation outright — both need many users
interacting with overlapping items. It points squarely at one family: **contextual bandits**,
which were designed for exactly this and were first deployed at scale for personalised news
recommendation, where every user is cold and the catalogue turns over daily. That is our problem
almost exactly: jobs expire in 24 hours, so every item is nearly new, forever.

### The algorithm: per-user LinUCB with the onboarding profile as its prior

For each user, keep a small linear model over job features, plus an uncertainty estimate.

```
score(user, job) = θ_u · x(job)          the learned preference
                 + α · uncertainty(x)     the exploration bonus
```

- `x(job)` is a feature vector: the existing sub-scores plus facets (source tier, category,
  seniority band, freshness, company-runs-own-ATS, title-term matches, ...).
- `θ_u` starts at the **onboarding profile**, not at zero. This is the part that solves cold
  start: on day one the model reproduces exactly today's rule-based behaviour, and every click
  moves it. There is no "wait for data" phase, and no cliff when data arrives.
- The **uncertainty term is the founder's "randomness/jitter"** — but principled. It does not
  send random jobs; it sends the jobs we are *least sure about*, which is exactly what answers
  "does this user actually want broader matches than they said?". Certainty is earned per
  feature, so the feed stops experimenting on dimensions it has already learned.

Why this and not the alternatives:

| Option | Verdict |
|---|---|
| **LinUCB / Thompson sampling (per user)** | **Chosen.** Learns from one user, from the first click. Exploration is built in, not bolted on. Interpretable. Tiny |
| Rocchio vector nudge | **Also in**, as a complement. Moves the user's embedding toward clicked jobs. Works from example one and improves the semantic feature that feeds the bandit |
| Beta counters per facet | Subsumed. LinUCB does the same job with feature interactions and proper uncertainty |
| Collaborative filtering / matrix factorisation | **Out.** Needs a population we do not have and may never need |
| Two-tower neural retrieval, GBDT ranker | **Out for now.** Needs training infra and thousands of labels. Revisit at ~1,000 active users |

### Making click-only learning actually work

The founder is right that the click is the signal. The hard part is the **negatives**: a job that
was delivered and not clicked might mean "not interested", or might mean "never opened Telegram".
Treating both as rejection teaches the model nonsense.

**The fix needs no extra UI.** A click on *any* job proves the user was looking at their feed at
that moment. So:

> Every job delivered in the same session as a click becomes a **confident negative**.
> Everything else is **unlabelled**, and is simply not trained on.

That converts weak, noisy negatives into reliable ones, and it costs the user nothing. It is the
single technique that makes "no buttons" viable.

**Second signal, free:** we already issue a per-user tracked link. A click means opened. If the
same user clicks the same job twice, or returns to it, that is a stronger signal than one tap.

**What we still cannot see:** whether they applied. Telegram cannot tell us, and the destination
is someone else's site. Worth knowing, not worth blocking on.

## 11.4 The threshold: the founder is right, with one correction

The founder's position: a hardcoded 0.50 for every user, job and category is wrong, and a
per-user threshold is better. **Agreed, and the data agrees** — the score is uncalibrated, so
0.50 means nothing consistent, and a job at 0.49 that this person would have loved is discarded
for no reason.

**The correction:** a per-user threshold *on an uncalibrated score* is still arbitrary — it just
moves the arbitrary number per person. Two changes make it principled:

1. **Calibrate the score into a predicted click probability** for that user. Then the threshold
   is a real quantity: "send it if this person is at least p% likely to open it." Isotonic
   regression on (score -> observed clicks), per user, falling back to the global curve while a
   user has little data.
2. **Let the threshold move itself.** A controller per user: if their recent click rate is below
   target, raise the bar; if above, lower it — they want more. That makes the threshold a
   *consequence* of engagement rather than a setting, and it is self-correcting for people whose
   taste changes.

The mode sets the **starting point and the floor** of that controller, not a fixed value.

### More levels

The founder asked for more than three. Two separate things get more granular:

- **The score becomes 0-100 continuous**, so ranking has as many levels as it needs. The three
  labels (Strong/Possible/Stretch) were always a lossy display of a continuous quantity.
- **Five modes instead of three**, so the platform/reputation dial is not so coarse:

| mode | platforms | employer bar | starting threshold |
|---|---|---|---|
| **1 Precise** | ATS only | well-known employers only | highest |
| **2 Strict** | ATS only | any real employer (no staffing shells) | high |
| **3 Balanced** | ATS + India-native | any real employer | medium |
| **4 Wide** | all platforms | any real employer | low |
| **5 Everything** | all platforms | no employer filter | lowest |

**No mode caps volume.** Every job that clears that mode's gates and threshold is sent. The mode
changes *what qualifies*, exactly as the founder described.

## 11.5 Reputation: a requirement with no data source

Modes 1-2 need "well-known employers", and we have nothing today. What the data says:

- **3,335 distinct companies** across 9,323 jobs.
- **1,079 companies arrive via their own ATS** — running your own Greenhouse/Lever/Ashby is a
  genuine signal that you are a real employer hiring directly.
- **Posting volume is an ANTI-signal.** The top posters are `Endeavoritsolution` (897 jobs),
  `Jobgether` (184), `Finitehrconsulting` (130), `Nexthire` (102), `Aarnahrsolutionspvtltd` (95)
  — staffing and consulting shells, not employers. My instinct that "many postings = established"
  was backwards, and worth recording so nobody re-derives it.
- The feed already has a recruiter/staffing name blocklist (`_is_blocked`) used only by the
  registry probes. **It is not applied to jobs.** Applying it is close to free and immediately
  improves modes 1-4.

**Proposed reputation score, from data we hold or can get free:**

| signal | source | cost |
|---|---|---|
| Runs its own ATS | already have | free |
| NOT on the staffing/consulting blocklist | already have, unused | free |
| Domain rank of the company's own site | Tranco top-1M list, downloadable | free |
| Consistent hiring over time, at sane volume | `seen_jobs` history | free |
| Curated list of well-known Indian employers | hand-written once, a few hundred names | a few hours |

That is enough for modes 1-2 without buying anything. A paid feed (Crunchbase, Clearbit) would
add funding stage and headcount — see 11.8.

## 11.6 What the model actually scores

Signals, with honest data coverage:

| signal | status | note |
|---|---|---|
| experience | keep, fix N4 | the guard tests only the lower bound |
| location | keep for ranking | rejection moves to the mode gate (fixes N1) |
| semantic (cosine) | **fix the input first** | 25 of 28 users have no vector |
| title-term match | NEW | title vs the user's own words; cheap and high-signal |
| freshness | NEW | a 2-hour-old job should beat a 20-hour-old one |
| source tier | gate + mild ranking term | already have |
| employer reputation | NEW | see 11.5 |
| ~~tech stack overlap~~ | **DEAD** | `tech_stack_must_have` is empty on 100% of jobs |
| ~~salary~~ | **DEAD** | `salary_range` is empty on 100% of jobs |

Both dead signals could be revived by extracting them from `job_summary`, which IS populated on
100% of jobs. That is a separate piece of work with real value — see 11.8.

**Badges** shrink accordingly: direct-from-company, posted-N-hours-ago, new-to-Pigeon,
reposted-role, match score. **Not** salary-disclosed (no data) and **not** applicant count (no
source).

## 11.7 Order of work

| # | Step | Why | Shippable alone |
|---|---|---|---|
| **M1** | Backfill `interest_vector` for all users; make `ideal_role` capture reliable | 89% of users are missing 40% of their score. The semantic feature is noise until this is done, and the bandit would learn from that noise | **Yes** |
| **M2** | Fix the rollup (W14); log the full feature vector and a session id with every delivery | Nothing is measurable or trainable without it. The session id is what makes confident negatives possible | **Yes** |
| **M3** | Apply the staffing blocklist to jobs; build the employer reputation score | Modes 1-2 cannot exist without it, and it improves every mode | **Yes** |
| **M4** | Extract tech stack + salary from `job_summary` | Revives two dead signals on 100% of jobs | **Yes** |
| **M5** | Five modes + per-mode gates (category, location, experience, platform, employer, freshness) | R2, corrected. Needs the onboarding rebuild for the question | With M6 |
| **M6** | Onboarding rebuild (R7) | Asks the mode question and the user's own words | With M5 |
| **M7** | 0-100 score + reason chips + badges | After M1 | After M1 |
| **M8** | **Per-user LinUCB** with the onboarding profile as prior; Rocchio vector nudge | The personalisation itself. Needs M2's logging to learn from | After M2 |
| **M9** | Per-user calibration + the self-adjusting threshold | Needs M8 and a few weeks of clicks | After M8 |

M1-M4 are all independently shippable and none of them need a decision. **M2 is the true
prerequisite for everything self-learning** — not because of volume, but because without the
session id we cannot tell a real rejection from a phone in a pocket.

## 11.8 What I would do differently with more resources

The founder asked to be told what is being dropped for cost, so it can be a decision rather than
an assumption.

| Wanted | Why it is not in the plan | What it would cost |
|---|---|---|
| **Full-covariance LinUCB** (d x d per user) | O(d²) per score. At 900 jobs x 1,000 users that is too slow for a fractional Render CPU, so the plan uses the diagonal approximation | A bigger Render instance. Buys modelling of feature *interactions* — "remote matters to me only for senior roles" |
| **LLM re-ranking of the top ~20 per user** | Per-call API cost | Roughly $0.01/user/day. **Probably the highest quality-per-rupee item on this list** — an LLM reading the actual job description against the user's own words would catch fit that no embedding does, and it can write the "why this job" line honestly |
| **LLM extraction of stack/salary/seniority** from every description | Per-job cost at ingest | Cheaper than re-ranking (once per job, not per user-job). M4 proposes a regex/local version; an LLM would be markedly better |
| **Paid company data** (Crunchbase, Clearbit) | Subscription | Funding stage, headcount, industry. Would make modes 1-2 genuinely good rather than merely defensible |
| **Two-tower neural retrieval / GBDT ranker** | Training infra, and thousands of labels we do not have | Not worth it below ~1,000 active users. Money does not fix the missing labels |

The first two are the ones I would actually push for. The LLM re-rank in particular fits the
product goal exactly: it is the difference between "these matched your filters" and "this one
fits you, and here is why".

## 11.9 How we will know it worked

Baseline: **CTR 0.43%**, 22 of 27 users with zero clicks, score with **no** relationship to
clicking.

| metric | now | target |
|---|---|---|
| Score predicts clicks | flat | monotonic — high score really does click more |
| Users with any engagement | 5 of 27 | most active users |
| CTR in Precise mode | n/a | this is where the founder's goal lives |
| Calibration error | unmeasurable | predicted vs observed within a few points |
| Per-user improvement over time | none | each user's CTR rises over their first weeks — **this is the real test of 11.3** |

The last row is the one that matters most. If a single user's feed measurably improves from their
own clicks alone, the core requirement is met. If it only improves once many users are active, we
have built the wrong thing.

## 11.10 Open questions

1. **Employer reputation.** A hand-curated list of well-known Indian employers is a few hours of
   work and unblocks modes 1-2 immediately. Worth doing, or hold out for a paid data source?
2. **LLM re-ranking** (11.8). Roughly $0.01/user/day, and the biggest single quality lever
   available. Worth the running cost?
3. **The user's own words.** The semantic signal leans on `ideal_role`, which only 1 of 28 users
   has filled in. Should onboarding make it required rather than an optional afterthought?
4. **Exploration budget.** The uncertainty term will sometimes send a job the model is unsure
   about. Is roughly 1 in 10 the right rate, or should it be gentler at first?
