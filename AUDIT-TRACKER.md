# Audit tracker - 2026-08-09

> **TEMPORARY FILE - DELETE BEFORE PUSHING TO GITHUB.**
> Everything durable in here must first be folded into `docs/` (there are already topic docs for
> every part of the architecture). Nothing in this file should reach a reviewer.


Working document for the audit of the four enabled feed adapters (ats, workday, niche, jobspy)
and the whole bot service including Discord. **Temporary** - delete once the items are closed.

Status key: `OPEN` · `IN PROGRESS` · `FIXED` · `WONTFIX (intended)` · `NEEDS DISCUSSION`

"Verified" = re-derived independently, not just agent-reported.

---

## A. BROKEN BEHAVIOUR (fixing first)

| # | Status | Symptom | Cause | Evidence |
|---|---|---|---|---|
| B1 | **FIXED 2026-08-11** | Only 15-20 jobs a day reach the user | Hard cap of 8 alerts per user per hour; overflow discarded, not queued | **Verified.** cap=8, not overridden. Real days 8,10,3,7,16,15,8 |
| B2 | **FIXED 2026-08-11** | The "no cap" feed setting is ignored | That control sets a DAILY cap only; the hourly 8 applies regardless | User has `max` saved, still gets 8-16 |
| B3 | OPEN | The jobs that arrive are the weakest matches | Delivery sorts oldest-first, so a scarce quota is spent on the oldest | 8 of 8 on 08-09 were "Possible"; batch p90 was 0.86; zero "Strong" |
| B4 | OPEN | Only Naukri ever arrives | Oldest-first + 200 cap lets one source fill every batch | Batch was 200/200 naukri |
| B5 | OPEN | Internshala, Unstop, SmartRecruiters have never delivered a single job | Consequence of B4 | 1,289 / 522 / 143 jobs, 0 delivered |
| B6 | OPEN | No entry-level jobs ever delivered | Consequence of B4/B5 | 0 delivered, 1,710 undelivered |
| B7 | OPEN | 55% of jobs can never be delivered | Already older than the 24h window at the moment they are written | **Verified.** 2,947/5,358. Cutshort 99.4%, Internshala 85%, LinkedIn 70% |
| B8 | OPEN | Only 4.5% of all jobs ever collected were delivered | Combined effect | **Verified.** 243 of 5,358; 89% now unreachable |
| B9 | **FIXED 2026-08-11** | The feed's "delivered" count is ~9x optimistic | Bot returns HTTP 200 as soon as fan-out finishes, regardless of outcome | 217 of 243 (89.3%) produced no delivery event |
| B10 | OPEN | Discord shows nothing | Code is fine; every failure is swallowed and logged as "broadcast complete" | 200 real jobs replayed: 0 exceptions, Discord reached 200/200 |
| B11 | OPEN | Discord likely wired for dev only | Only `DISCORD_BOT_TOKEN_DEV` exists; every other secret has both forms | **Verified: no Discord vars in .env at all** |
| B12 | **FIXED 2026-08-11** | Whole service can freeze | A field >4095 chars puts the message chunker in an infinite loop on the shared event loop | Reproduced: 59 empty chunks/60 iterations, ~5MB/s growth |
| B13 | **FIXED 2026-08-11** | A Telegram-rejected message counts as delivered and is blocked 45 days | Send error caught, returns normally | Contradicts stated guardrail |
| B14 | OPEN | One real user: zero alerts in nine months | Saved categories use old names; matching is exact string equality | `software development and engineering` vs `software engineering and development` |
| B15 | OPEN | `/start` mid-setup erases answers; `/preferences` deactivates an active user | Handler rewrites the record with defaults | Bot literally tells the user to run /start |
| B16 | OPEN | Setup can complete with zero categories | Stale wizard buttons never expire | User looks complete, receives nothing |
| B17 | OPEN | Discord posts senior roles labelled "Fresher / Any" | Discord reads a field the Telegram path writes; Telegram early-returns skip it | Docs claim both surfaces "always agree" |
| B18 | **GONE 2026-08-11** | Users can exceed the hourly cap | Count read, send, then write - not atomic | Reproduced: cap 8, user got 10 |
| B19 | OPEN | Onboarding instant matches bypass every filter | Skips cap, dedup, relevance floor, source bar | Then re-sent minutes later as duplicates |
| B20 | **FIXED 2026-08-11** | A failing delivery run reports success | Outcome is "error" only if everything failed | 199 failures + 1 success logs `ok` |
| B21 | OPEN | Jobs permanently lost when a write fails | ATS/Workday persist the board ETag BEFORE the pipeline writes | Board answers 304 next time |
| B22 | **FIXED 2026-08-11** | Delivery ticks silently skipped | Every scheduled job except source ticks lacks a misfire grace; default is 1 second | 15 min of delivery lost per drop |
| B23 | OPEN | Turning a deliver flag on later never rescues jobs | `delivered` written once via insert-only and never updated | |
| B24 | OPEN | A fully blocked source reports healthy | Exception raised only if every target is "broken"; all-blocked counts as 0 broken | Reports healthy with zero jobs |
| B25 | **MOOT 2026-08-10** | Embedding sweep can stop permanently | One bad document fails the whole batch; next tick refetches the same batch | Latent, backlog currently 0 |
| B26 | OPEN | Duplicate jobs written | Dedup is read-then-write with no unique constraint | 45 duplicate keys present |
| B27 | **FIXED 2026-08-11** | One DB blip poisons the connection until restart | Singleton cached before the connection is attempted | |
| B28 | **PARTLY FIXED 2026-08-11** | Service can hang | No DB timeout; synchronous driver on the shared event loop | Bounded worst case 11.6 min for one alert |
| B29 | **FIXED 2026-08-11** | A rate-limited alert is lost | No retries anywhere; Telegram rate limiter not wired up | |

---

## B. WRONG DATA

| # | Status | Symptom | Cause | Evidence |
|---|---|---|---|---|
| W1 | OPEN | Wrong-city jobs delivered (Rajsamand, Ahmedabad, Supa) | Bot never filters by city, only ranks. Wrong city = 0.40, floor = 0.5 | **Verified.** combined 0.683. Real: 0.683 / 0.674 / 0.579 |
| W2 | OPEN | A job with NO location outranks one in a wrong city | Missing = 0.60 neutral, wrong city = 0.40 | **Verified.** 0.808 vs 0.683 |
| W3 | **FIXED 2026-08-02** | The only thing location rejects is a job honestly labelled "India" | That is the sole 0.15 value | **Verified.** 0.454 |
| W4 | OPEN | Gachibowli/Ameerpet/Secunderabad/Madhapur/HITEC City score same as Rajasthan | 80-neighbourhood list is wired only to the is-India gate, for ATS/Workday only | All 0.40 |
| W5 | **FIXED 2026-08-02** | A Chennai user misses most Chennai jobs | Multi-city strings collapse to one city by hard-coded list order; "pune" always wins | 149/209 Chennai, 227/376 Bangalore |
| W6 | OPEN | Far-away jobs show as perfect matches | 20% of jobs stored as a bare state; 5 states map to one city | "Warangal, Telangana" scored 1.0 for Hyderabad |
| W7 | OPEN | Non-India jobs in an India feed | Naukri never calls the is-India gate | Dubai, Nepal, UAE, DR Congo |
| W8 | **FIXED 2026-08-02** | An 8-year engineer perfectly matches an intern posting | Feed writes `Entry-level` (hyphen), bot list has `entry level` (space) | **52.5% of corpus** parses to 0-100 yrs, scores 1.000 for every level |
| W9 | OPEN | Senior roles stored as entry-level | Board "Associate" tag overrides the title | 23 rows incl. Staff Software Engineer |
| W10 | OPEN | Jobs demanding 20-25 years | Company age read as a requirement | 55 rows banded 12+ |
| W11 | OPEN | Junior roles banded senior | Parser mis-read | `intern` to 8-10 yrs |
| W12 | OPEN | Graphic design jobs in a tech feed | One incidental "UI/UX" in a skills list buys a tech bucket | 53 jobs titled "Graphic Design" |
| W13 | OPEN | Real tech jobs dropped | Classifier knows "developer", not "development" | Mobile App Development, Distributed Systems, Information Technology |
| W14 | OPEN | Click-through rate reads 0.0 | Rollup sleeps 24h before first run, resets on restart, double-counts | 8 real clicks, 0 counted; 33% phantom impressions |
| W15 | OPEN | Location text cut mid-word | Truncated at 60 chars | "...Ramgarh, Jha" |
| W16 | **NEVER AN ISSUE (bot)** | Seniority metrics understate | Band reads the lower bound | "3-8 years" labelled junior |
| W17 | OPEN | Duplicate jobs across boards | Dedup key includes location; boards write it at different granularity | 22/22 overlapping pairs failed to collapse |

---

## C. MISSING FUNCTIONALITY

| # | Status | Gap | Impact |
|---|---|---|---|
| M1 | OPEN (worse than reported) | "Delhi/NCR" matches **0 jobs on BOTH clusters** | **Verified. 7 of 33 prod users store `Delhi/NCR`**; 12 store the typo `Banglore` (9 hits vs 3,251 for `Bangalore`); 5 store `Bengaluru` (0 hits). Only 1 prod user stores a working value |
| M2 | OPEN | Three of eight categories have no Discord channel | 791 jobs (15%) silently skipped |
| M3 | OPEN | Discord has no click tracking | Telegram wraps links per user; Discord uses the raw link |
| M4 | OPEN | Onboarding step 2 (full-time vs internship) never read | The answer does nothing |
| M5 | OPEN (numbers corrected) | The "verified" quality bar admits **4.4% on dev but 75.2% on PROD** | The two clusters have different source mixes. Prod currently ingests no aggregators. The button still shows no share either way. 2 prod users have picked `verified` |
| M6 | OPEN | Delivery caps have no environment override | The two most important numbers need a redeploy to change |
| M7 | OPEN | New search terms never reach a warm queue | Seeding only when the queue is completely empty |
| M8 | OPEN | No alert when a source produces mostly too-old jobs | The data to detect it is already computed |

---

## D. SECURITY

| # | Status | Issue |
|---|---|---|
| S1 | OPEN | Open redirect: the click endpoint 302s to whatever URL is in the token, no scheme/host check. `javascript:`, `data:`, `file:`, `//evil.example.com` all accepted |
| S2 | OPEN | A hardcoded fallback secret is committed to the repo; config validation does not require the real one |
| S3 | OPEN | `Bearer None` authenticates if the API key is unset. Validation does not check it. Comparison is not timing-safe |
| S4 | OPEN | Metrics endpoint unauthenticated; `/docs`, `/redoc`, `/openapi.json` public |
| S5 | OPEN | Discord embeds not escaped - markdown injection into an official-looking embed |
| S6 | OPEN | Intake accepts unbounded input, no rate limit. 100MB body and 10M-char title accepted; each unauthenticated request writes a billable log line |
| S7 | OPEN | Job links leak the recipient's Telegram user ID (base64, no key needed) |

---

## E. URL LENGTH

| # | Status | Detail |
|---|---|---|
| U1 | OPEN | Median link 237 chars, of which only 83 is the real job URL. 126-char fixed overhead. Naukri 289 median / 442 max. A 7-char code + server lookup gives 49 chars (-79%) and preserves all four current functions |

---

## F. POSSIBLY INTENDED - discuss before touching

| # | Item | Note |
|---|---|---|
| I1 | Naukri fetched country-wide with no city | Deliberate, measured coverage decision. Not the bug, but it makes the bot the only place a city can be applied |
| I2 | Discord has no location filter | By design, community channels |
| I3 | 20-minute grace for jobs owing a description | Deliberate |
| I4 | "trusted" source bar default drops aggregators | 34.6% of supply |
| I5 | 21-day repost ledger | Working correctly, 2,771 reposts suppressed |

---

## G. RULED OUT (do not re-investigate)

- Discord category routing - 85% map correctly, the old drift is genuinely fixed
- Oversized/malformed Discord embeds - 0 violations across all 5,358 jobs
- The Telegram path crashing before Discord runs - 200 jobs replayed, 0 exceptions
- **The relevance floor being too strict** - lowering 0.50 to 0.40 delivers EXACTLY ZERO extra jobs; there is a hole in the score distribution between 0.40 and 0.50 caused by an experience rule that hard-floors to 0.1
- Telegram HTML escaping of job text - correct
- Admin commands reachable by normal users - properly gated
- The seen-jobs ledger losing keys in production - it does not; the gap was a dev reset
- Fingerprint over-suppression - 5,358 jobs to 5,313 keys, 1.01x


---

## H. RE-VERIFICATION AGAINST THE WORKTREE BOT - 2026-08-09

The original bot audit ran against `projects/pigeon-bot-service`, **the wrong copy**. This section
re-verifies every bot-side finding against the only copy that matters:
`worktrees/pigeon-feat-improvments/bot` @ `fix/matching-and-delivery`. That copy is now the sole
source of truth; the other one is out of scope permanently.

**Feed-side rows (B1-B8, B21-B26, W9-W13, W15, W17, M6-M8) were NOT re-checked here** - they were
audited against the correct feed copy already and stand unchanged.

### THE BIGGEST CORRECTION: there is a PRODUCTION cluster, and every earlier number was dev-only

|  | dev | **PROD** |
|---|---|---|
| jobs | 5,358 | **12,770** |
| users | 2 | **33 (28 active)** |
| active but silently switched OFF | 0 | **2** |
| users storing `Delhi/NCR` (matches 0 jobs) | 1 | **7** |
| `verified` source bar admits | 4.4% | **75.2%** |

**Verified independently.** Prod has no aggregator sources at present, which is why the quality-bar
percentages invert. Any finding quoted as a percentage must now name its cluster.

### Already fixed - close these, do not re-fix

| # | Verdict | Fixed by |
|---|---|---|
| W3 | `India` no longer scores 0.15 - it now scores **0.60** | `ea739d3`, 2026-08-02 |
| W5 | Multi-city strings now credit EVERY listed city. **Verified:** Chennai vs "Hyderabad, Chennai, Bangalore" = **1.0** | `ea739d3`, 2026-08-02 |
| W8 | The `Entry-level` hyphen mismatch is gone. **Verified:** an 8+ year user now scores **0.1** on an Entry-level job, not 1.0 | `ea739d3`, 2026-08-02 |
| W16 | Never an issue in the bot - its band function reads the UPPER bound. "3-8 years" correctly bands senior | n/a |
| S4 (path) | `/metrics` serves at the path scrapers use | `f737dec`, 2026-08-06 |
| S4 (auth) | Never an issue - the bearer gate existed in the mounted version too | n/a |

### Still present, re-verified with fresh numbers

| # | Verdict | Detail |
|---|---|---|
| W1 | STILL PRESENT | **Verified:** wrong city = 0.40, combined 0.6826, floor 0.5 - passes. **25 of 67 real delivered alerts (37.3%) went to a city the recipient never selected** |
| W2 | STILL PRESENT, now WIDER | Missing location 0.60 beats a wrong city 0.40. W3's fix routed bare `India` to the same 0.60, so a nationwide posting now outranks a rejected city by 50% |
| W4 | STILL PRESENT | **Verified:** Gachibowli / Ameerpet / Secunderabad / Madhapur / HITEC City / Kondapur / Whitefield / Powai all score **0.40** vs the parent city. Only works if the posting also names the city |
| W6 | STILL PRESENT, shipped to users | **Verified:** "Warangal, Telangana" scores a perfect **1.0** for a Hyderabad user, and a real delivery went out at rank 1.0 labelled "Strong". Only 5 states are mapped; the other 9 score 0.40 for their own metro |
| B14 | STILL PRESENT, live | **Verified:** 1 of 2 dev users matches nothing at all. The repair path RE-SAVES the broken data: dead categories render no checkbox but stay in the selection and are written back on Confirm |
| B15 | STILL PRESENT, both halves | `/start` mid-setup erases categories, locations, ideal role AND the interest vector. The flag flips on the Confirm tap, not the command. **2 of 28 active prod users are in this dead state** |
| B16 | PARTIALLY PRESENT | The three Confirm buttons ARE guarded now, but the last three steps are not, and activation happens in a `finally:` with no check that any category is selected. Reachable in code; no live user in that state |
| B19 | STILL PRESENT | **89 of 165 real prod instant cards (54%) score below the relevance floor** and would never be sent normally. Freshers receive "10+ years" and "15+ years" cards |
| M1 | STILL PRESENT, worse | See the corrected row above - 7 prod users affected |
| M4 | STILL PRESENT | Job type is written and read by nothing. Internship is 13.5% of prod jobs |
| M5 | Numbers corrected | See the corrected row above |
| S1 | STILL PRESENT | **Verified:** a token round-trips `javascript:alert(1)` straight into a 302 `Location` |
| S2 | STILL PRESENT | **Verified:** with nothing configured the signing secret is the literal `pigeon-dev-secret` from the repo |
| S3 | STILL PRESENT | **Verified:** `Bearer None` authenticates when the key is unset |
| S5 | STILL PRESENT | Discord embed description, location and salary all render injected markdown links |
| S6 | STILL PRESENT, worse | The body is parsed BEFORE the key is checked - 32 MB unauthenticated accepted in 0.06s. `/c/` is also unrated and each hit writes a row |
| S7 | STILL PRESENT | Token decodes with no key |
| U1 | Numbers corrected | Across all 5,358 rows: median tracked link **246** chars vs a **90**-char job URL. 126-char fixed overhead confirmed exactly |

### NEW findings, only visible in this copy

| # | Severity | Finding |
|---|---|---|
| N1 | **Wrong data** | **No location value on earth can now cause a rejection.** W3's fix made the 0.15 floor unreachable dead code; the minimum is 0.40, which always clears the relevance floor. 0 of 367 distinct real location values score below 0.40 |
| N2 | **Wrong data** | **The semantic signal is silently dropped on 55% of real deliveries** (37 of 67), with no log and no metric. When dropped, the location weight rises and wrong-city jobs score HIGHER. Cause not isolated |
| N3 | **Wrong data** | The semantic signal carries the largest weight (40%) but has almost no range - cosine spans only 0.15 across the entire corpus, acting as a near-constant multiplier rather than a ranker |
| N4 | **Broken behaviour** | The fresher/junior guard tests only the lower bound with a strict `>`, so a 1-2 year user gets "3-8 years" jobs labelled **Strong**. The same pattern in the Discord gate lets **1,386 of 5,358 jobs (25.9%)** past a freshers-only filter |
| N5 | **Broken behaviour** | Two of nine onboarding location buttons produce an empty preview by construction, and a third (`Banglore`) is a stored typo |
| N6 | **Broken behaviour** | The free-text "ideal role" prompt has no timeout and no persistence: a restart loses the answer silently, and hours later an unrelated message becomes the user's ideal role and is embedded into 40% of their match score |
| N7 | **Broken behaviour** | `update_user_field` has no upsert and never checks whether anything matched, so a missing document makes every onboarding write a silent no-op while the wizard advances |
| N8 | **Missing** | There is no way for a user to see their current settings, or change one thing. Every change means the full 6-step wizard - which is the thing that switches them off |
| N9 | **Missing** | Instant-match cards omit the Experience line entirely, carry no match label and no tracked link, and can be six weeks old under a heading that says "the latest jobs for you" |
| N10 | **Security** | One secret does two unrelated jobs: with `CLICK_SECRET` unset, the worker API key both authenticates the feed and signs click tokens. Rotating either breaks the other |
| N11 | **Security** | Click tokens carry no timestamp and no nonce, so a leaked or forged link works forever and cannot be revoked without breaking every link ever sent |
| N12 | **Broken behaviour** | `/metrics/` with a trailing slash now returns 404 after the path fix - any scraper still configured that way breaks silently |
| N13 | **Wrong data** | Two disagreeing source rankings: the instant-match showcase demotes SmartRecruiters to a default tier, and on prod SmartRecruiters is the LARGEST source at 3,030 jobs |

### Ruled out in this copy

- The relevance floor being too strict - a job with no location and no experience still scores 0.60 and passes
- Discord category routing and embed size - 0 violations across all real jobs
- Metrics endpoint auth - the gate was always there; it fails open only when the token is unset
- CRLF response splitting on the redirect - Starlette percent-encodes the header value
- Discord `@everyone` injection - embed content never triggers mentions
- The bot's experience band reading the lower bound - it reads the upper bound and always has

### Delivery and API - re-verified, all STILL PRESENT

| # | Verdict | Detail re-measured against this copy |
|---|---|---|
| B9 | **FIXED 2026-08-11** | **217 of 243 (89.3%) reproduces exactly**, and is not a TTL artefact (same result from the 45-day fingerprints). Of the 243, 128 legitimately had no eligible subscriber, but **89 were matched and then dropped**. On 2026-08-08 the feed flipped **219 jobs to delivered in two minutes**; the user got 3 that hour, 15 that day |
| B12 | **FIXED 2026-08-11** | The chunker hangs when the long field is NOT the first line. company / location / salary all hang past 50,000 iterations; title and url are fine. **Proven to block the event loop**: a 0.1s heartbeat got 0 ticks in 3 seconds. The whole process freezes, including /health |
| B13 | **FIXED 2026-08-11** | Only `BadRequest` is mis-handled - it returns True. `RetryAfter`, `TimedOut` and `Forbidden` all correctly return False. So the ONE error meaning "your message is broken" is the one counted as delivered, fingerprinted for 45 days, and metered as success |
| B18 | **GONE 2026-08-11** | Reproduced with the real read-send-write ordering: 5 concurrent alerts at 7/8 end at **12**. Real data max is exactly 8, because only one user has traffic and the feed pushes serially. **Bigger hole beside it:** the cap check fails OPEN on any Mongo error, bypassing cap, daily cap and 45-day dedup |
| B20 | **FIXED 2026-08-11** | The broadcaster COMPUTES matched/sent/suppressed and logs them, but the function returns None so they never leave the process. All seven distinct outcomes return the same 200 and the same body |
| B27 | **FIXED 2026-08-11** | After one failed connect, the second `Database()` returns a **half-built cached object with no collections**. The consequence is worse than a crash: the subscriber lookup catches the AttributeError, returns [], and the service logs "no subscribers" and returns **200** forever until restart |
| B28 | **PARTLY FIXED 2026-08-11** | 19 Mongo round trips per job alert, all synchronous on the shared event loop. **Worst case ~97s, ~194s with retries, and UNBOUNDED if a connection hangs** - `socketTimeoutMS` is None and there is no CSOT timeout |
| B29 | **FIXED 2026-08-11** | `AIORateLimiter` has never existed in this repo (`git log -S` returns nothing). `RetryAfter(30)` is logged and dropped; `retry_after` is never read. The broadcaster uses a bare Bot, so PTB's limiter would not apply even if configured |
| W14 | STILL PRESENT, all four parts | Double-count proven on a mongomock replay: 3 runs turned 2 impressions into 6. Sleeps 24h BEFORE the first run and has no watermark, so any restart inside a day means it never runs. **8 real clicks, 0 counted.** Events older than 24h are skipped entirely and then TTL'd away |

### Cap numbers, confirmed

Hourly cap **8**, env-overridable. Daily caps come from a dict literal with **no env override**:
max 100000 / high 40 / moderate 20 / light 10. Three problems: "no cap" is false (the hourly 8 makes
the real ceiling 192/day, and the one real `max` user peaks at 23/day); `PER_USER_DAILY_CAP` is
effectively dead because a missing intensity resolves to the "moderate" key rather than the default;
and several settings use bare `int()` so an empty env value crashes the service at import.

### More NEW findings from the delivery pass

| # | Severity | Finding |
|---|---|---|
| N14 | **GONE 2026-08-11** | The cap/dedup check fails OPEN on any database error, so one Mongo hiccup bypasses the hourly cap, the daily cap and the 45-day dedup for that job |
| N15 | **FIXED 2026-08-11** | Discord is skipped entirely whenever the Telegram path raises - they share one try block, Telegram first. The feed then gets a 500 for a job Telegram may have partly delivered, and retrying is not idempotent on the Discord side |
| N16 | **FIXED 2026-08-11** | `alerts_sent{status="failed"}` undercounts, because B13 puts rejected messages in the delivered bucket. The failure panel cannot show the most common real failure |
| N17 | **FIXED 2026-08-11** | A failed fingerprint write is swallowed, so the user has the message but nothing records it and the next push sends it again |
| N18 | **Wrong data** | Click events have no per-user-per-job dedup and no rate limit. Already visible: one job has two clicks 41 seconds apart from the same user |
| N19 | **Broken behaviour** | The analytics rollup also runs synchronous Mongo on the event loop - roughly 64 blocking round trips today, growing linearly, freezing the service while it runs |
| N20 | **Broken behaviour** | The intake accepts `dict` with no schema. `ProcessedJobAlert` is imported and never used. This is the door B12 comes through |


---

## I. CLOSED BY THE DELIVERY WORK - 2026-08-11

Both repos, committed. Verified end to end on dev; prod untouched throughout.

| # | Was | Now |
|---|---|---|
| B1, B2 | 15-20 jobs/day; the "no cap" setting ignored | **Caps deleted** (R1). 79 real prod user-days sat at exactly 20 |
| B9, B20 | Feed's delivered count ~9x optimistic; all outcomes returned the same 200 | Batch endpoint returns `{accepted, matched, enqueued, failed}` |
| B12 | One long field froze the whole process, `/health` included | `rfind` returns **0**, not -1, when the text starts with a newline. Fixed, plus an iteration ceiling |
| B13 | A Telegram-rejected message counted as delivered and blocked for 45 days | Returns False, so it is never fingerprinted |
| B18, N14 | Cap race; the cap check failed open past cap + dedup | The caps are gone, so both cease to exist |
| B22 | Delivery ticks silently skipped (1-second misfire grace) | Grace = one full cadence; delivery is a push anyway now |
| B27 | One DB blip poisoned the singleton until restart | Built locally, published last |
| B28 | Unbounded hang; ~19 Mongo round trips per job | Timeouts set; batch intake removes most round trips. **Partly open:** the driver is still synchronous on the event loop |
| B29 | No rate limiter; `RetryAfter` ignored | Token buckets 1/sec per chat + 28/sec global; a 429 requeues and pauses |
| N15 | Discord skipped whenever Telegram raised | Separate try blocks |
| N16 | `alerts_sent{failed}` undercounted | Follows from B13 |
| N17 | A failed fingerprint write was swallowed | Logged; the send is not recorded as delivered |
| B7 (partial) | 55% of jobs already too old when written | Unchanged - **push speed cannot fix this.** Source freshness, belongs to matching |

### Also fixed, from the embedding work (2026-08-09/10)

| # | Now |
|---|---|
| N2 (job half) | Job vectors are written INLINE before the Mongo write. **The user half is still open** - 25 of 28 active prod users have no `interest_vector` |
| B25 | Moot: the embedding sweep no longer exists |

### Still open - see PART 10 of IMPLEMENTATION-PLAN.md for the ordering

**Matching** (the next phase, and now the only volume control): N1, N2 user half, N3, N4, W1,
W2, W4, W6, W9-W13, W15, W17, B14, M1, N5.
**Onboarding** (R7): B15, B16, B19, M4, N6-N9.
**Security** (untouched): S1, S2, S3, S5, S6, S7, N10, N11.
**Feed-side**: B21, B23, B24, B26, M7, M8.
**Smaller**: B28 remainder, 4.2, W14 (rollup), U1, Grafana panels, Discord (deferred).
