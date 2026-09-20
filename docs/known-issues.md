# Known Issues

## Multi-domain calibration blockers — open (2026-09-05)

Tracked implementation:
[multi-domain-source-expansion-plan](multi-domain-source-expansion-plan.md).

- **Workday is role-unfiltered but still safety-bounded.** It reads up to 50 20-row pages per
  tenant. A tenant reporting more than 1,000 India-search results can still hide roles beyond that
  rail; `workday_pagination_rail` makes the truncation observable.
- **Workday listing breadth is bounded, but description enrichment is serial per host.** The
  2026-09-08 delivery-disabled sweep used all 76 active production catalog rows (49 normalized
  endpoints) in ordinary eight-board batches. A large tenant can return hundreds of India rows;
  their description requests then pin that batch for many minutes, and the harness checkpoints
  only after the batch completes. The final seven batches fetched 1,053 raw rows and took 23.4
  minutes; their last batch fetched 749 and spent 18.6 minutes in source work. All 76 identities
  were checked: 55 ended `ok`, 19 valid-empty, and two case aliases for the same Dell endpoint
  ended `error`. This is source I/O latency rather than matcher compute. Keep the bounded production
  batch/cadence, make enrichment resumable before relying on catalog-wide diagnostics, and do not
  increase query count to hide the bottleneck.
- **Niche is not one all-domain surface.** Unstop is mixed-domain, while current Cutshort and
  Internshala slugs are technology-oriented.
- **JobSpy is technology-query-driven.** Indeed/LinkedIn terms and Naukri's `dept:tech` sweep need
  source-specific widening before calibration.
- **Warm JobSpy registries do not reconcile vocabulary.** Terms added to code are seeded only when
  the target table is empty; removed terms remain scheduled.
- **The current proxied matrix is near theoretical capacity.** Fifty naive shared role terms add
  roughly 7,800 required polls/day. Widening needs yield/cost/lag scheduling rather than all roles ×
  all locations.
- **Missing embeddings cross the current boundary.** The pipeline stores and pushes embedding
  failures, and the current bot can match them without semantics. Add explicit status/version and
  quarantine/retry behavior.
- **Unknown job type is fabricated as full-time.** Pipeline normalization and several adapters use
  that default, which can bypass the bot's hard job-type preference as domain coverage widens.

These are production-readiness blockers for multi-domain calibration, not authorization to restore
category filtering.

## Findings from the 2026-08-27 production audit

Read-only replay of all 39,242 stored jobs (2026-08-16..26) and all 49,462 `delivery_events`,
plus **1,356 job descriptions re-fetched from the live boards** to check the stored experience
against what the posting actually says.

Everything in the FEED is fixed and written up in
[pipeline-and-filtering](./pipeline-and-filtering.md) — categorisation, the step-4 routing,
experience grounding, and the India gate's city coverage. What is listed here is what those
scripts found that the feed cannot fix on its own.

### 1. Onboarding offers nine cities; 13.4% of the corpus can match none of them — OPEN (bot)

`MAJOR_LOCATIONS` (`bot/telegram_service/handlers/decorators.py`) is Remote, Bangalore,
Hyderabad, Pune, Mumbai, Delhi/NCR, Chennai, Kolkata, Gurgaon. Measured over 39,242 stored jobs,
**5,273 (13.4%), of which 4,674 were delivered**, sit in a location that maps to none of those
and therefore score the flat 0.4 `DEFAULT_PRIORITY_SCORE` for every user, whatever they chose.

The feed side of this is fixed (localities now fold to their metro, the state suffix no longer
masks the city). What is left is genuinely an onboarding decision, because the remaining places
are **not suburbs of any metro** and mapping them to one would be false data:

| would-be option | jobs in the 10-day corpus |
|---|---|
| Ahmedabad (+ Surat, Vadodara, Rajkot, Gandhinagar) | ~1,000 |
| Kochi / Kerala (+ Thiruvananthapuram, Kozhikode, Thrissur) | 473 |
| Chandigarh / Mohali tricity (+ Ludhiana) | 365 |
| Coimbatore (+ Madurai, Trichy, Salem) | 263 |
| Jaipur (+ Udaipur, Jodhpur) | 229 |
| Indore / Bhopal | 199 |
| a bare "India" (nationwide postings) | 1,289 |

Six more buttons would bring roughly 2,300 of the 5,273 into reach. The 1,289 bare-"India" rows
are a separate question — the bot currently reads "india" as neutral, which is defensible, but
it is 3.3% of the corpus sitting permanently at neutral.

**Related, and it is a scoring bug rather than a coverage one:** `LOCATION_MAP` maps
`tamil nadu → chennai`, `karnataka → bangalore`, `maharashtra → mumbai` as a *substring* scan.
Until the feed change above, "Madurai, Tamil Nadu" therefore matched a Chennai user — a city
500 km away — and the same for Nashik/Mumbai, Mangalore/Bangalore, Hosur/Chennai. The feed now
emits the bare city so the fallback cannot fire on it, but the state map should probably apply
only when the location names *no* city at all.

### 2. Historical volume finding — resolved as a precision contract, not a limiter

One user received **29,076 pushes in 10 days**, peaking at **5,363 in a single day**. Across all
7 active users: 49,462 pushes, **88 apply-clicks (0.18%)**. By the bot's own honest label,
**84% of every push scored below Strong (0.75)** — `wide` mode delivers from 0.35 up, and the
hourly (8) and daily (20) caps were removed on purpose (`bot/telegram_service/outbox.py`).

This is the same finding as the "wide mode delivers weak matches" section below, now with the
delivered numbers attached. It establishes the cost of false-positive relevance decisions; it
does **not** authorize a notification quota.

**Accepted 2026-09-05:** do not restore a daily cap, top-K, percentile quota, diminishing bar,
or digest suppression. Replace the relative membership gate with calibrated role admission and
applicability gates, then send every passing job. A relevant market burst is product value; an
irrelevant burst is a matching defect. See the bot's
[personalization implementation plan](../../bot/docs/personalization-implementation-plan.md).

### 3. The semantic signal barely discriminates — OPEN (bot)

`sem` (bge-small cosine, job vs user interest vector) is **40% of the match score** and its whole
observed range across 49,462 real pushes is **0.79 – 0.85** (p25 0.813, p75 0.843). A clearly
non-software job scores 0.814 against a genuine one's 0.828 — a 1.4-point gap on a 100-point
scale. The ordering is right, the separation is not, so a weighted geometric mean built on it
cannot pull a bad job below a floor. Worth checking whether the user vector is built from enough
text, and whether cosine should be rescaled before it enters the mean.

### 4. 781 of 808 Internshala jobs were stored and never delivered — **FIXED 2026-08-27**

The premise was wrong. Internshala **does** publish a posted date, on the card, in
`.detail-row-2`. `_IS_DATE_RE` -- the regex that decides whether there is a date to hand to
`parse_relative_date` -- listed `today`, `just posted` and `N days ago` but **not "Just now"**,
and that is the phrase on every freshly posted card.

It is the cruellest possible version of the bug. Internshala's internship listing is
recency-ordered, so the feed meets a new posting at the top of page 1 within minutes of it
appearing -- while it still reads "Just now". The row was written with `published_time = None`,
the delivery query filters `published_time: {"$gte": cutoff}`, Mongo `$gte` skips nulls, and the
job was invisible to delivery for its whole 10-day life. It never recovered either: by the time
the card reads "1 day ago", its URL is in the seen-cache and is never parsed again. **The
fresher the posting, the more certain it was to be lost.**

Measured live on three listing pages: 96 of 100 cards parsed before, and every miss read "Just
now". After widening the phrase list: **150 of 150**. The hard rule the founder wanted kept is
untouched -- `parse_relative_date` is still the authority and still returns `None` rather than
guessing `now()` (guardrail #4), so a genuinely dateless row is still stored and not delivered.

### 5. `staffing_shell` flagged Tata Consultancy Services — **FIXED 2026-08-27**

`BLOCKLIST_NAME` matches company-name substrings, so `"consultancy"` caught **Tata Consultancy
Services (708 jobs)**, `"global services"` caught Dentsu Global Services, and the explicit
`"t-systems"` entry caught Deutsche Telekom's IT arm. Those are among the largest direct tech
employers in India -- a candidate competes to get into TCS.

Fixed with an `EMPLOYER_ALLOWLIST` checked before the blocklist, rather than a cleverer pattern:
there is no structural difference between "Tata Consultancy Services" and "Sarthee Consultancy",
only knowing which is which. Flagged rows **2,272 → 1,526**; TCS **708 → 0**; the still-flagged
list is Jobgether, Techila Global Services, Orcapod, Quess, Randstad, Adecco and the rest of the
genuine staffing firms. Extend the allowlist freely -- a wrong entry costs one company's shell
postings going unmarked, which is the cheap direction.

Still true, and still the reason this was low-urgency: nothing reads the field yet
(`grep staffing_shell bot/` returns nothing).

### 6. Locations: the city gap and the foreign leak — **BOTH FIXED 2026-08-27**

Of 39,242 stored jobs, 2,272 have a location `is_india()` rejects. Almost all are `Remote`
(1,879) or `Hybrid` (67), which is by design — India-native sources are deliberately not re-gated.
The remaining **324 (274 delivered)** split two ways:

- **Genuinely foreign** — **FIXED 2026-08-27.** 70 rows (68 of them delivered) advertising work
  in Germany, Oman, Dubai, Malaysia, Qatar, Saudi Arabia, Canada, Singapore, Nigeria, Uganda,
  Tanzania, Japan, Australia and the USA — almost all Naukri, which genuinely carries overseas
  postings for Indian candidates. `is_foreign()` is the negative half of the `is_india` pair and
  is applied at the same fetch seam, in the JobSpy and Niche adapters. It fires only on a
  location that NAMES a country or capital outside India **and** carries no India marker, so it
  can never drop an India job — `is_india` is consulted first and wins, which is what keeps
  "Bangalore, Singapore" and "Mumbai, Dubai". Country names that are also ordinary words or US
  states (Georgia, Jordan, Turkey, Chad, Mali) are deliberately absent, same rule as the city
  list.
- **Real Indian places missing from `_CITY_RE`** — **FIXED 2026-08-27.** Tested against a
  254-name list of India's larger cities and IT districts, the gate recognised only 58% of them;
  107 names, including Kota, Jodhpur, Gandhinagar, Tiruppur, Rourkela, Hosur, Vapi, Khammam,
  Imphal, Kharagpur, Pimpri-Chinchwad, Sriperumbudur and Nanakramguda, were missing. On ATS and
  Workday the gate runs at FETCH, so each was a job dropped before storage — no counter, no log
  line, nothing in the corpus to notice it by. Coverage is now 93%; the residual 18 are names
  like `bally`, `mango`, `loni` and `rajpur` that are also ordinary words, and they are
  deliberately excluded under the same rule that removed the bare airport codes.
- **`normalize._CITY_CANON`** gained the same places plus the IT localities, so a job in
  Nanakramguda or Whitefield now reads (and matches) as Hyderabad or Bangalore. Distinct cities
  keep their own name — see item 1 above for why.

### Two things that are working, measured, so nobody re-opens them

- **Dedup.** Across 49,462 pushes, only **11** were a repeat of the same (user, title, company)
  — 0.02%. The gap-aware ledger is doing its job.
- **Malformed/blank accounting.** `detail_status="pending"` is 0 across the whole corpus and
  blank companies are 2.1%.

---

## M0 storage capacity — broad match + hardened adapters (2026-08-15)

**Status:** OPEN. Monitoring for 2 more days (until ~2026-08-17), then decide on a code/TTL change.

### What happened
- Deployed hardened adapters (niche, jobsbyteo) + selected **wide / broad match** in onboarding on 2026-08-14 ~10:00.
- Within 24h: **19,336 jobs ingested** (`added_at >= now-1d`), **26K docs** in `jobs`, **~6,000+ delivered** to Telegram.
- Atlas M0 (512 MB) capacity alert fired: `projected 91% of 512 MB`, `Now: 79 MB (15%)`, `Projected steady state: 467 MB at 10d retention`.

### Current collection sizes (from Atlas, 2026-08-15)
| Collection | Storage | Docs | TTL |
|---|---|---|---|
| jobs | 55.71 MB | 26K | 10d (`expireAt`, `feed/src/database/db.py:165`) |
| seen_jobs | 2.92 MB | 48K | **60d** (`SEEN_TTL_DAYS`, `feed/src/config.py:531`) |
| delivery_events | 1.97 MB | 13K | 10d (`ts`, `bot/database/db.py:151`) |
| job_stats | 1.02 MB | 8.3K | 10d (`last_event_ts`, `bot/database/db.py:164`) |
| delivered_fingerprints | 315 KB / 942 KB index | 6.8K | **DELETED 2026-08-12 per `bot/database/db.py:141` but still present** — prune candidate |

### Why this is dangerous (the projection is optimistic)
The projection at `feed/main.py:109` only models the `jobs` collection and freezes everything else:
```
projected_mb = other_mb + (ingest_24h * _RETENTION_DAYS * kb_per_job / 1024)
```
- `other_mb` is treated as **fixed at today's size**. But `delivery_events` and `job_stats` carry a 10-day TTL and their current size reflects the OLD lower rate — at the new ~6K delivered/day they grow to a larger steady state (delivery_events ≈ 35–45 MB, job_stats ≈ 7–10 MB).
- `seen_jobs` carries a **60-day TTL**, not 10. It is the dedup memory and now grows daily because broad match checks far more jobs. It keeps filling for ~2 months; at day 10 it is only ~35 MB but by day 60 ≈ **170 MB**. None of this is in the 467 MB figure.
- True 10-day steady state ≈ jobs (~400–550 MB) + grown others ≈ **~540 MB → over 512 MB**.

### The real ceiling is lower than the code comment claims
`feed/main.py:78` says "~40k/day" headroom, but that uses a **stale 1.12 KB/job** cost. Measured now: `jobs_mb*1024/n_jobs` ≈ **2.45 KB/job** (`feed/main.py:107`) — 2.2× higher (inline 384-dim embeddings + indexes). Real M0 ceiling ≈ 512 MB / 2.45 KB ≈ **209k jobs steady-state ≈ 21k/day**. Current ingest is **19,336/day = already at the wall**.

### Weekend effect (partial mitigation)
The warning's 19,336/day is a single 24h sample assumed to repeat. Steady state follows the *average* day. Quiet weekends (few hundred/day) lower the average, so the real 10-day steady state may land near 90% rather than over. This is a coin-flip margin, not a guarantee — and `seen_jobs` keeps growing past day 10 regardless.

### Dead weight to prune
`delivered_fingerprints` still exists (942 KB index) although the bot code deleted it 2026-08-12 (`bot/database/db.py:141`). That is exactly the "prune untracked docs" the alert names.

### Recommended actions (not yet applied — awaiting monitor data)
1. Lower `_RETENTION_DAYS` (10 → 5–7) in `feed/src/database/schemas.py:7` — biggest immediate win; halves `jobs` + `job_stats` footprint. (Note `feed/src/pipeline/pipeline.py:85` reads it too; keep in sync.)
2. Narrow the broad match in onboarding (root cause of the 6,000+ volume) — fixes recall-vs-precision, not just storage.
3. Prune the dead `delivered_fingerprints` collection.
4. Plan to move off M0 — `seen_jobs` at 60-day TTL will outgrow any small tier regardless of jobs retention.

### Decision
Continue at current settings for 2 more days; observe actual growth (especially weekend dip) before editing code/TTL. Revisit 2026-08-17.

---
---

## Matching / scoring calibration — wide mode delivers weak matches (2026-08-15)

**Status:** OPEN. Code read complete; the exact intended thresholds are to be supplied by the
founder (see "Decision" below) — this section records what the code actually does.

### Goal mismatch
The founder wants delivered jobs to be ~8-9/10 "the user can easily click and apply" — i.e.
roughly the **Strong** tier (score ≥ 0.75). The current delivery path does **not** enforce that,
which is why the 24h broadcast was ~6,000+ alerts (too many, mostly weak).

### How the score is built (`bot/telegram_service/scoring/soft_scorer.py`)
- Score = **weighted geometric mean** of 7 soft signals in `[0,1]` (`match_score`, `soft_scorer.py:267-283`).
  Weights (`bot/core/config.py:188-194`): **semantic 0.35, experience 0.31, location 0.22,
  job_type/source/employer/freshness 0.03 each** (sum 1.0).
- Multiplied by a per-user `taste_multiplier` — but taste weights start at **1.0** (seed state,
  `soft_scorer.py:11`, `279-280`), so today it has **no effect yet**.
- Honest label (`soft_scorer.py:286-292`): **Strong ≥ 0.75, Possible ≥ 0.55, Stretch < 0.55**.
  There is **no 0-10 scale in code** — "8-9/10" is the desired precision, not a current metric.

### How delivery decides (`bot/telegram_service/broadcaster.py` + `bot/core/config.py:235-244`)
- `get_user_matching_parameters` maps mode → `(source_bar, relevance_floor)`:
  - **precise** → ATS only, floor **0.65**
  - **balanced** → ATS + native, floor **0.50**
  - **wide** → ATS + native + aggregator (LinkedIn/Indeed/job boards), floor **0.35**
- A job is delivered if `score["total"] >= u_floor` (`_rank`, `broadcaster.py:427`). So **wide
  delivers everything from 0.35 upward** — the majority are Stretch/Possible, not Strong.
- **Exploration** (`broadcaster.py:431-460`): even below-floor jobs can be enqueued, up to
  `EXPLORE_PER_DAY = 2`/user/day (default), so sub-0.35 jobs also slip in.
- **Dead knob:** `JobBroadcaster.__init__` takes `match_threshold: int = 50` (`broadcaster.py:198`)
  but ranking never uses it — the score is 0-1, so 50 is meaningless. Confusing leftover.

### Why 6,000+ on wide
Floor 0.35 + all source tiers + (presumably broad onboarding categories) + 2 exploration
slots/user/day = high volume of mostly weak matches. This is the opposite of the 8-9/10 goal,
and it also drives storage (every delivered job writes `delivery_events` + `job_stats`).

### Calibration levers (to be decided with founder)
- Raise the wide (and/or balanced) relevance floor toward ~0.6-0.75.
- Reconsider the exploration budget for wide.
- Possibly reweight so "easy to apply" (Strong) correlates with what gets delivered.
- Remove or actually wire the dead `match_threshold` knob.

### Decision
Founder will supply the exact discovered finding / intended thresholds next; then implement.

---
---

## Prior findings (archived 2026-08-15 — kept so nothing is lost)

# Known issues / cleanup backlog

Non-blocking inconsistencies found while writing the docs (2026-07-20). None affect the launch —
the pipeline ingests and runs correctly. Fix these in a future iteration.

## Resilience - one bad external field can crash a whole source run (partially fixed 2026-07-23)

- **Unguarded per-item loops in the DISABLED source adapters - fix before enabling each one.**
  Root cause of the 2026-07-23 incident: a Keka-family ATS board returned `job_type` as a numeric
  `2`; the per-record build was unguarded, so that single job raised, aborted the ENTIRE ATS run,
  and after 3 consecutive runs tripped the source circuit breaker (admin-alerted). The same shape
  of bug - `(field or "").strip()` on a raw API value in a per-item loop with no try/except, plus
  `parse_relative_date` on a non-string - still exists in the adapters that are currently OFF:
  **niche** (`src/adapters/niche.py`) and **wellfound** (`src/adapters/wellfound.py`).
  (`src/adapters/naukri.py` was deleted 2026-08-08; the client that replaced it coerces its raw
  fields with `str(...)` and drops an unusable row rather than raising.) When any board they read returns a non-string `title`/`location`
  (or a bad `posted`), the whole source run aborts and its breaker trips.
  → Before bringing a source online, wrap its per-item loop body in try/except (skip + count the
  bad row) or `str(...)`-coerce the raw fields the way **jobspy** already does
  (`src/sources/jobspy.py` `_clean`/`str(...)` - the safe reference pattern).

  Already fixed for the ENABLED sources (2026-07-23): `pipeline.ingest` now skips + counts a
  `malformed` record instead of aborting the batch; `normalize_job_type` coerces a non-string
  type to a safe default; the ATS + Workday adapter loops `str(...)`-coerce `title`/`location`;
  and `parse_relative_date` no longer throws on a non-string.

## JobSpy / LinkedIn tier — open before or soon after enabling

- ~~Naukri holds 588 proxied targets that cannot succeed.~~ **FIXED 2026-08-08.** The `406` was
  never a captcha: the endpoint gates on one computable header. Naukri now runs on its own client
  inside this tier and returned 692 jobs on its first live run. See
  [sources-and-adapters.md](./sources-and-adapters.md).
- **A rotated `nkparam` key would look exactly like throttling.** `406` means both "this IP has
  been asked too much" (the normal case, measured) and "your token is structurally wrong" (what
  happens if Naukri rotates the RSA key or changes the plaintext). The client maps it to BLOCKED,
  which is right for the common case, so a key rotation would present as a permanently blocked
  source rather than an alert. The distinguishing signal is that a rotation fails on EVERY proxy
  at once and never recovers -- nothing watches for that yet.
- **The per-IP volume ceiling is bounded but not pinned, and recovery is slow.** Measured
  2026-08-08:

  Watched for **three hours** afterwards, one probe every four minutes:

  | IP | volume spent | outcome over the 3h watch |
  |---|---|---|
  | proxy 2 | light use only | clean throughout |
  | proxy 1 | 400 requests in 20 min (~1,200/h) | **never stabilised** -- still alternating 200/406 at the 3h mark |
  | laptop | ~2,000 requests over the session | **refused for the entire 3 hours** (~4h since throttle), no recovery at all |

  So the wall is cumulative per IP, the block long out-lives the burst that caused it, and a
  heavily burned IP does not come back the same working day. An earlier note here said it
  "clears gradually" -- that was written from the first 40 minutes and was too optimistic.

  **Production is far under it.** 147 Naukri targets polled every ~1.9h at ~1 request each is
  **~41 requests/hour/phone on two phones** (83 on one) -- roughly 3% of the rate that caused
  trouble. `Config.PROXY_SITE_HOURLY_CAP` rests a phone at 300/h so a runaway matrix cannot reach
  the wall either. What is NOT yet proven is a full day at production volume; the measurements
  above are burst tests, and only a soak will confirm there is no daily ceiling underneath.
  This matters more than it looks: a mobile IP cannot be rotated on demand -- it needs airplane
  mode on a phone somebody is using -- so a burned IP cannot simply be replaced.
- **The classifier over-keeps on Naukri, and it is the ONLY coverage gap left.** Measured against
  a keyword-less, department-less city feed (see below), coverage is **182/190 = 95.8%** -- and all
  8 misses are our own classifier's false positives, not jobs Naukri hid: "Environmental
  Engineer", "Assistant Highway Engineer", "Graduate Engineer" at a construction firm,
  "Estimation and Planning Engineer" at a property developer, "Inside B2B Sales Executive". Of the
  real tech jobs in that sample we found **182 of 182**. So the work left is precision, not reach.
- ~~~1.5% of Naukri rows are not software jobs.~~ **FIXED 2026-08-08.** `NON_TECH_RE` gained the
  trade disciplines and an `(ing)?` on each (the alternation sits inside `\b(...)\b`, so
  "mechanical engineer" could never match "Mechanical ENGINEERING Professional"), plus a small
  `HARD_NON_TECH_RE` checked BEFORE the bucket match -- needed because "HVAC Application
  Engineer" was kept by the `application engineer` bucket at step 1, before any veto ran.
  Validated against 4,601 stored jobs from 8 sources: **11 changed, all correct drops, none newly
  kept, none re-bucketed**, and all 36 hand-picked risky tech titles survived (Site Reliability
  Engineer, Software Engineer - Pharma Domain, Broadcasting Platform Engineer).
  **Residual: one title**, "Manager QA(Biotech)". Vetoing "biotech" outright would drop a real
  "Biotech Data Scientist", so the dual-use domains are deliberately left out of both lists.
- **One phone does not meet the freshness target at the current matrix size.** 1,752 LinkedIn
  targets need two healthy devices: 2 phones give a 1.42h hot interval (~2.0h worst
  posted→delivered), 1 phone gives 2.47h (~3.05h, over). The promise holds in the normal state
  and degrades on a single phone — a deliberate trade against permanently capping coverage.
- **Cold start is ~2.8h per sweep** (every row new, so ~12 requests per target instead of ~2.7).
  One-time and self-resolving, but the first day is slower than steady state.
- **Coverage is ~85%, not 100%.** Measured against an independent sample for one city; the
  residual is a long tail with no family left (`Oracle Fusion HCM`, `Oracle EPM`, `MDM
  Developer`). Those Oracle terms scored *marginal* (4–7 kept-new) rather than ADD, so they are
  headroom rather than an oversight.
- **`linux administrator` classifies as ui/ux and product design.** A classifier bug, not a
  search one: it inflates that bucket and hides an infrastructure term.
- **The `broken` verdict has never fired against the live board.** Every other verdict was
  confirmed live; `broken` (markup changed) is verified only synthetically.
- **No multi-day soak has been run.** Everything is single-run plus a validated lag model. The
  steady-state distribution needs the scheduler running for hours, which belongs after merge
  behind `JOBSPY_DELIVER=0`.

## Cosmetic / stale docs

- **`tests/manual_tests/dev_run_once.py` docstring is stale.** The script runs ATS *and* Workday,
  but its docstring still calls it `dev_ats_once.py` and describes it as ATS-only. → Update the
  docstring.
- **Janitor docstring is wrong.** `maintenance.cleanup_stuck_jobs` resets a job stuck in
  `processing` to **`failed`** (the enrichment loop re-picks `failed` jobs), but its docstring says
  it puts them "back to the queue" (implying `pending`). Behaviour is correct; the docstring lies.
  → Fix the docstring.
- **`DEPLOY.md` is stale.** It still calls the deploy "manual" when the real trigger is the
  `production`-branch push (see [ci-cd-and-deploy](./ci-cd-and-deploy.md)). → Update it.
  (`README.Docker.md` was the other half of this item; it was default `docker init` scaffold
  referencing port 8000 / amd64 and was deleted on 2026-08-02. `README.md` now carries the real
  entry points.)

## Dead references

- **Legacy `low_signal` filter still in the delivery worker.** The pipeline no longer emits
  `quality_tier=low_signal` (retired — see [decisions-log](./decisions-log.md)), but the delivery
  poll still carries `quality_tier != "low_signal"` (`src/delivery/worker.py`). Harmless (it's
  fail-open and never matches a current doc), just confusing. → Remove it.
  (Reviewed 2026-07-23: the previously-noted `ghost` value in the metrics `reason` label is no
  longer present in `src/metrics.py` — only the delivery-worker filter remains.)

## Worth verifying (possible data impact)

- **`total` vs `total_count` drift between the two importers.** `tools/cc_duckdb_import.py` seeds
  new boards with `$setOnInsert: {total_count: 0, india_count: 0}` (matching the catalog schema the
  registry reads), but `tools/bigquery_import.py` seeds `{total: 0}` — the wrong field name. The
  ~1,682 BigQuery-seeded boards therefore carry an unused `total: 0` and are missing
  `total_count`/`india_count`. Low impact (these are seed-only values that polling overwrites), but
  a real inconsistency. → Unify `bigquery_import.py` to `total_count`/`india_count`; optionally a
  one-line Mongo `$rename` on the existing docs.

---

## Delivery status (updated 2026-07-23)

- **Delivery is now ENABLED.** Previously (2026-07-20) it was gated OFF (`DELIVERY_ENABLED=0`,
  `delivered = 0` despite ~780 jobs/day ingested). It now runs in prod: `DELIVERY_ENABLED=1` with
  `ATS_DELIVER=1` / `WORKDAY_DELIVER=1`. Freshness caveat to watch now that it is live: the
  delivery poll only pushes jobs whose `published_time` is within `MAX_DELIVER_AGE_HOURS` (24h) -
  a job with a null/missing posting date is stored but NEVER delivered (Mongo `$gte` skips nulls),
  and a board whose posting is older than 24h is stored but not pushed. See
  [configuration](./configuration.md) and [delivery](./delivery.md).
