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
| B1 | OPEN | Only 15-20 jobs a day reach the user | Hard cap of 8 alerts per user per hour; overflow discarded, not queued | **Verified.** cap=8, not overridden. Real days 8,10,3,7,16,15,8 |
| B2 | OPEN | The "no cap" feed setting is ignored | That control sets a DAILY cap only; the hourly 8 applies regardless | User has `max` saved, still gets 8-16 |
| B3 | OPEN | The jobs that arrive are the weakest matches | Delivery sorts oldest-first, so a scarce quota is spent on the oldest | 8 of 8 on 08-09 were "Possible"; batch p90 was 0.86; zero "Strong" |
| B4 | OPEN | Only Naukri ever arrives | Oldest-first + 200 cap lets one source fill every batch | Batch was 200/200 naukri |
| B5 | OPEN | Internshala, Unstop, SmartRecruiters have never delivered a single job | Consequence of B4 | 1,289 / 522 / 143 jobs, 0 delivered |
| B6 | OPEN | No entry-level jobs ever delivered | Consequence of B4/B5 | 0 delivered, 1,710 undelivered |
| B7 | OPEN | 55% of jobs can never be delivered | Already older than the 24h window at the moment they are written | **Verified.** 2,947/5,358. Cutshort 99.4%, Internshala 85%, LinkedIn 70% |
| B8 | OPEN | Only 4.5% of all jobs ever collected were delivered | Combined effect | **Verified.** 243 of 5,358; 89% now unreachable |
| B9 | OPEN | The feed's "delivered" count is ~9x optimistic | Bot returns HTTP 200 as soon as fan-out finishes, regardless of outcome | 217 of 243 (89.3%) produced no delivery event |
| B10 | OPEN | Discord shows nothing | Code is fine; every failure is swallowed and logged as "broadcast complete" | 200 real jobs replayed: 0 exceptions, Discord reached 200/200 |
| B11 | OPEN | Discord likely wired for dev only | Only `DISCORD_BOT_TOKEN_DEV` exists; every other secret has both forms | **Verified: no Discord vars in .env at all** |
| B12 | OPEN | Whole service can freeze | A field >4095 chars puts the message chunker in an infinite loop on the shared event loop | Reproduced: 59 empty chunks/60 iterations, ~5MB/s growth |
| B13 | OPEN | A Telegram-rejected message counts as delivered and is blocked 45 days | Send error caught, returns normally | Contradicts stated guardrail |
| B14 | OPEN | One real user: zero alerts in nine months | Saved categories use old names; matching is exact string equality | `software development and engineering` vs `software engineering and development` |
| B15 | OPEN | `/start` mid-setup erases answers; `/preferences` deactivates an active user | Handler rewrites the record with defaults | Bot literally tells the user to run /start |
| B16 | OPEN | Setup can complete with zero categories | Stale wizard buttons never expire | User looks complete, receives nothing |
| B17 | OPEN | Discord posts senior roles labelled "Fresher / Any" | Discord reads a field the Telegram path writes; Telegram early-returns skip it | Docs claim both surfaces "always agree" |
| B18 | OPEN | Users can exceed the hourly cap | Count read, send, then write - not atomic | Reproduced: cap 8, user got 10 |
| B19 | OPEN | Onboarding instant matches bypass every filter | Skips cap, dedup, relevance floor, source bar | Then re-sent minutes later as duplicates |
| B20 | OPEN | A failing delivery run reports success | Outcome is "error" only if everything failed | 199 failures + 1 success logs `ok` |
| B21 | OPEN | Jobs permanently lost when a write fails | ATS/Workday persist the board ETag BEFORE the pipeline writes | Board answers 304 next time |
| B22 | OPEN | Delivery ticks silently skipped | Every scheduled job except source ticks lacks a misfire grace; default is 1 second | 15 min of delivery lost per drop |
| B23 | OPEN | Turning a deliver flag on later never rescues jobs | `delivered` written once via insert-only and never updated | |
| B24 | OPEN | A fully blocked source reports healthy | Exception raised only if every target is "broken"; all-blocked counts as 0 broken | Reports healthy with zero jobs |
| B25 | OPEN | Embedding sweep can stop permanently | One bad document fails the whole batch; next tick refetches the same batch | Latent, backlog currently 0 |
| B26 | OPEN | Duplicate jobs written | Dedup is read-then-write with no unique constraint | 45 duplicate keys present |
| B27 | OPEN | One DB blip poisons the connection until restart | Singleton cached before the connection is attempted | |
| B28 | OPEN | Service can hang | No DB timeout; synchronous driver on the shared event loop | Bounded worst case 11.6 min for one alert |
| B29 | OPEN | A rate-limited alert is lost | No retries anywhere; Telegram rate limiter not wired up | |

---

## B. WRONG DATA

| # | Status | Symptom | Cause | Evidence |
|---|---|---|---|---|
| W1 | OPEN | Wrong-city jobs delivered (Rajsamand, Ahmedabad, Supa) | Bot never filters by city, only ranks. Wrong city = 0.40, floor = 0.5 | **Verified.** combined 0.683. Real: 0.683 / 0.674 / 0.579 |
| W2 | OPEN | A job with NO location outranks one in a wrong city | Missing = 0.60 neutral, wrong city = 0.40 | **Verified.** 0.808 vs 0.683 |
| W3 | OPEN | The only thing location rejects is a job honestly labelled "India" | That is the sole 0.15 value | **Verified.** 0.454 |
| W4 | OPEN | Gachibowli/Ameerpet/Secunderabad/Madhapur/HITEC City score same as Rajasthan | 80-neighbourhood list is wired only to the is-India gate, for ATS/Workday only | All 0.40 |
| W5 | OPEN | A Chennai user misses most Chennai jobs | Multi-city strings collapse to one city by hard-coded list order; "pune" always wins | 149/209 Chennai, 227/376 Bangalore |
| W6 | OPEN | Far-away jobs show as perfect matches | 20% of jobs stored as a bare state; 5 states map to one city | "Warangal, Telangana" scored 1.0 for Hyderabad |
| W7 | OPEN | Non-India jobs in an India feed | Naukri never calls the is-India gate | Dubai, Nepal, UAE, DR Congo |
| W8 | OPEN | An 8-year engineer perfectly matches an intern posting | Feed writes `Entry-level` (hyphen), bot list has `entry level` (space) | **52.5% of corpus** parses to 0-100 yrs, scores 1.000 for every level |
| W9 | OPEN | Senior roles stored as entry-level | Board "Associate" tag overrides the title | 23 rows incl. Staff Software Engineer |
| W10 | OPEN | Jobs demanding 20-25 years | Company age read as a requirement | 55 rows banded 12+ |
| W11 | OPEN | Junior roles banded senior | Parser mis-read | `intern` to 8-10 yrs |
| W12 | OPEN | Graphic design jobs in a tech feed | One incidental "UI/UX" in a skills list buys a tech bucket | 53 jobs titled "Graphic Design" |
| W13 | OPEN | Real tech jobs dropped | Classifier knows "developer", not "development" | Mobile App Development, Distributed Systems, Information Technology |
| W14 | OPEN | Click-through rate reads 0.0 | Rollup sleeps 24h before first run, resets on restart, double-counts | 8 real clicks, 0 counted; 33% phantom impressions |
| W15 | OPEN | Location text cut mid-word | Truncated at 60 chars | "...Ramgarh, Jha" |
| W16 | OPEN | Seniority metrics understate | Band reads the lower bound | "3-8 years" labelled junior |
| W17 | OPEN | Duplicate jobs across boards | Dedup key includes location; boards write it at different granularity | 22/22 overlapping pairs failed to collapse |

---

## C. MISSING FUNCTIONALITY

| # | Status | Gap | Impact |
|---|---|---|---|
| M1 | OPEN | "Delhi/NCR" matches 0 of 5,358 jobs in onboarding instant matches | 132 stored as "Delhi"; every Delhi user told "no matches yet" |
| M2 | OPEN | Three of eight categories have no Discord channel | 791 jobs (15%) silently skipped |
| M3 | OPEN | Discord has no click tracking | Telegram wraps links per user; Discord uses the raw link |
| M4 | OPEN | Onboarding step 2 (full-time vs internship) never read | The answer does nothing |
| M5 | OPEN | The "verified" quality bar admits 4.4% of jobs | Button says "Fewer, cleaner"; default "trusted" drops 34.6% |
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
