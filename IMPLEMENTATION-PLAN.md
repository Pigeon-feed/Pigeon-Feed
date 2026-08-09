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

## PHASE 3 - Delivery without caps

Depends on Phase 2 (the dial must exist before the caps come out).

- **3.1** Per-user queue with the fast path, drained at the rate limit (Part 2).
- **3.2** Honour 429 and `Retry-After`; retry rather than drop.
- **3.3** 3-minute notification window per user (R4); delete the old burst logic (R5).
- **3.4** A Telegram rejection must never be recorded as delivered, and must not block the job
  for 45 days.
- **3.5** Round-robin the feed's delivery batch across sources, so one source stops filling every
  batch. Internshala, Unstop and SmartRecruiters have never delivered a single job.
- **3.6** Give the feed's delivery cap and window environment overrides (the window stays 24h by
  rule; it should still be readable rather than buried).

**Done when:** a user receives every matching job, paced, with one notification per 3 minutes,
and nothing is lost on restart.

---

## PHASE 4 - Make failures visible

- **4.1** The bot returns real counts instead of a bare 200; the feed records what actually
  happened rather than assuming success.
- **4.2** Delivery run outcome must not log "ok" when 199 of 200 failed.
- **4.3** A fully blocked source must not report healthy with zero jobs.
- **4.4** Fix the analytics rollup: it double-counts, sleeps 24h before its first run, resets on
  restart, and has recorded 0 of 8 real clicks.

---

## PHASE 5 - Crash and hang safety

- **5.1** The message chunker infinite loop - one field over 4095 characters freezes the entire
  service, including the health check.
- **5.2** Database timeouts; the synchronous driver on the shared event loop.
- **5.3** The connection singleton poisoned by one failure until restart.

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
