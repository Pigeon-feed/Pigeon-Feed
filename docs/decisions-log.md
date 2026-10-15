# Decisions log

A running record of the major design decisions, each with a **Status**. Entries marked
**Superseded** describe designs that were tried and replaced — **do not revive them**. Entries
marked **Active** describe how the code works today.

---

## Accepted for the next implementation (not yet live)

### Widen ATS, Workday, niche, and JobSpy before final bot calibration
Final role thresholds must be measured on the heterogeneous supply the product will actually
serve. Expansion runs first in development/shadow mode with personalized delivery disabled.
Work includes Workday pagination, non-tech Cutshort/Internshala slugs, site-specific JobSpy/Naukri
queries, and role-by-source coverage reports. **Status: Accepted 2026-09-05.**

### Query-target reconciliation, not seed-if-empty
Adding terms to code must add them to a warm JobSpy registry, preserve unchanged target state, and
retire removed terms. Use a version/fingerprint and truncation guard analogous to board-catalog
reconciliation. **Status: Accepted 2026-09-05.**

### Capacity-aware role probes, not a Cartesian query explosion
Start with country-level or platform-native taxonomy probes. Promote them from measured marginal
unique yield, precision, unmet role supply, cost, and queue lag; add city variants only when they
produce incremental coverage. Reserve a small probe allocation for roles without current demand.
**Status: Accepted 2026-09-05.**

### Query provenance is not role truth
Store the retrieval target and vocabulary version, but never classify, embed, or gate the job from
the query that found it. The calibrated bot matcher may assign multiple role affinities or abstain.
**Status: Accepted 2026-09-05.**

### Missing and unknown fields stay explicit
Add embedding status/model version and field provenance to the shared job contract. Vectorless jobs
are retried/quarantined from personalized delivery; unknown employment type is not defaulted to
full-time. **Status: Accepted 2026-09-05.**

Full sequence: [multi-domain-source-expansion-plan](archive/multi-domain-source-expansion-plan.md).

---

## Filtering & quality

### The category classifier is deleted (2026-09-04)
**Decision:** `classify_category` and its ~760 lines of rules are gone, along with the
`category` field on `JobSchema` and in the delivery payload. All three call sites removed:
`pipeline.ingest`, `adapters/ats.fetch`, `adapters/workday.fetch`. **`is_india`, `is_foreign`,
`guess_experience` and `_is_blocked` survive untouched** — this removed the CATEGORY gate, not
the quality gates.

**Why:** it was rejecting **41% of everything that reached it** — measured 2026-09-03,
~2,954 jobs/day, cumulative 10,458 dropped against 15,117 written. And they were real jobs:
`NON_TECH_RE` dropped on `sales`, `human resource`, `finance`, `accountant`, `teacher`,
`civil engineer`. Per source, non-tech as a share of what each saw:

    ats        367,113 rejected   58% of the India roles on those boards
    workday     12,067            47%
    jobspy       9,281            42%
    niche        1,346            50%

ATS and Workday were the biggest and the least visible: they gate inside `fetch()`, so their
rejections landed on `feed_gate_rejected_total{gate="not_tech"}` rather than
`feed_jobs_dropped_total{reason="nontech"}`, and looked like zero on the obvious metric.

Company boards post every role a company hires for. The bot now targets on the user's
ideal-role vector, so an eight-bucket filter upstream of a 384-dimensional one was the blunt
instrument overruling the sharp one. **Status: Active.**

### The job vector embeds the TITLE and nothing else (2026-09-04)
**Decision:** `job_embed_text` returns the bare title. It was
`title · company · category · location · job_summary`.

**Why:** measured over 500 real production jobs against realistic role queries —

    text                                        mean     std    top10   lift
    title·company·category·location·summary    0.544   0.045    0.683   3.06
    title                                      0.536   0.060    0.733   3.29

+33% spread and +27% lift, for less text. `std` is the whole ranking signal: a vector that
scores every job the same cannot rank. The boilerplate was not neutral filler either — a row
titled "Inventory Manager" carried "software engineering and development" **twice** (the
category field, and again inside the templated summary), so a misclassification was being
written into the vector space. Every other field already has its own scorer on the bot side, so
including them counted each twice while diluting the only thing the vector is for.

The templated `job_summary` generator (`f"{category.title()} role at {company}."`, 98% of rows)
went with it. **Status: Active.**


### Scam-only hard drop + source-trust label
**Decision:** the pipeline's only hard drop is a scam (`ghost.hard_reject`). Quality is a
source-trust *label* (`quality_tier` ∈ {`verified_ats`, `likely_real`}), not a filter; per-user
quality is the bot's `source_bar`. **Why:** over-filtering at ingest is unrecoverable; recall the
corpus, let the bot do precision. **Status: Active.** See
[pipeline-and-filtering](./pipeline-and-filtering.md).

### 12-signal ghost filter + `verified/likely/low/ghost` scheme
**Decision (retired):** a multi-signal ghost detector (age/evergreen/category/staffing/role-
mismatch) plus a 4-way `quality_tier`. **Why dropped:** brittle and dropped real jobs; the signals
didn't generalize. **Superseded by** "scam-only hard drop + observed-behavior trust scoring" (the
`seen_jobs` ledger + source-trust label). **Status: Superseded.** (The delivery worker still filters
a legacy `low_signal` value, but the pipeline no longer produces it.)

### Repost handling → the gap-aware `seen_jobs` ledger
**Decision:** repost/age-laundering is handled by a gap-aware ledger — a `dedup_key` seen within
`LEDGER_GAP_DAYS` (21) is a continuous repost (dropped); seen after a longer gap it's a new hiring
cycle (re-delivered fresh). **Why:** data-driven observed behavior beats a heuristic
"is-this-a-repost" score. **Status: Active.**

### India gate at the global adapters, not the pipeline
**Decision:** `is_india` is applied job-level inside the ATS/Workday adapters; the pipeline does
not filter by India. **Why:** India-native sources' "Remote" means India-remote — a global gate
would wrongly drop them. **Status: Active.**

### Word-bounded regex; airport codes removed
**Decision:** all location/category matching is boundary-anchored; bare 2–3 letter airport codes
(`blr`/`hyd`/`del`/`amd`/…) were removed from the India city regex. **Why:** as `\b`-tokens they
false-matched foreign strings ("Del Mar, CA", "AMD"); the `.net`/`intern` bug family is the same
class. **Status: Active.**

---

## Board discovery & registry

### Offline discovery tools (BigQuery + Common Crawl)
**Decision:** board discovery runs in two offline tools (`tools/bigquery_import.py`,
`tools/cc_duckdb_import.py`), ~quarterly, writing the durable Mongo catalog. **Why:** discovery is
heavy and infrequent; it shouldn't live in the running server. **Status: Active.** See
[board-discovery](./board-discovery.md).

### In-app Common-Crawl / OSS-repo discovery
**Decision (retired):** enumerate boards from inside the running feed. **Why dropped:** heavy,
slow, and coupled discovery to the hot path. **Superseded by** the offline BigQuery/CC tools;
`sources/ats.py` is now fetch-only. **Status: Superseded.**

### "BigQuery deferred"
**Decision (updated):** the BigQuery/HTTP-Archive importer was originally deferred. **Now run**
quarterly (queries validated) for the 6 global ATS + Workday. **Status: Active** (was: deferred).

### CT / SecurityTrails / aggregator discovery
**Decision (retired):** Certificate Transparency (crt.sh), SecurityTrails passive DNS, and
aggregator outbound-link harvesting as discovery sources. **Why dropped:** CT sees only wildcarded
platform infra (no tenants); SecurityTrails has no free tier; aggregator harvesting is fragile.
**Status: Superseded** (by BigQuery + Common Crawl). See
[board-discovery](./board-discovery.md#retired-discovery-approaches-do-not-revive).

### Hybrid Priority Scheduler (HPS), 3 live queues
**Decision:** poll cadence is `HPS = 1 + velocity + hiring_window + tech_heavy` → fast/medium/slow/
floor queues, plus new (probation) and dormant, all collapsed to one `next_poll_at` epoch. **Why:**
react to observed India-hiring behavior, not a fixed schedule. **Supersedes** the earlier 5-tier
backoff ladder. **Status: Active.** See [registry-and-scheduler](./registry-and-scheduler.md).

### Earlier 5-tier backoff scheduler
**Decision (retired):** a fixed 5-tier backoff ladder. **Superseded by** the HPS 3-queue scheduler.
**Status: Superseded.**

### Two-store registry (Mongo catalog + local SQLite)
**Decision:** durable board identity in Mongo; hot poll state in a local SQLite file that never
writes back to Mongo. **Why:** keep thousands of poll-state writes off the free-tier M0 connection
cap; survive box wipes via re-bootstrap. **Status: Active.**

### Event-driven catalog sync (no recurring migration)
**Decision:** the SQLite engine syncs from Mongo via bootstrap-if-empty + a fingerprint-gated
reconcile. **Why:** a recurring full re-import is wasteful when the catalog changes ~quarterly; the
`registry_meta` version stamp makes the common case a no-op. A recurring migration is explicitly
rejected. **Status: Active.**

---

## Delivery & architecture

### Single writer / single pusher
**Decision:** only the pipeline writes `jobs`; only the delivery worker pushes to the bot; stages
coordinate through `jobs.status`. **Why:** removes the two-paths-disagree bug class. **Status:
Active.**

### Separate paced delivery worker (in-fetcher push removed)
**Decision (updated):** delivery is a separate, paced worker. **Supersedes** the old in-fetcher
push (jobs posted the moment they were scraped) and the two divergent bot-client paths (now one
`BotClient`). **Status: Active.** See [delivery](./delivery.md).

### Instant sends, freshness-gated; anti-spam split
**Decision:** push jobs instantly (not a digest), only within `MAX_DELIVER_AGE_HOURS` (24h). The
feed delivers; the bot owns per-user matching, caps, and dedup. **Why:** freshness is the product
edge; the bot owns per-user volume. **Status: Active.**

### Embedding is INLINE on the ingest path, and there is NO sweep

**2026-08-09 / 2026-08-10.** `pipeline.ingest` embeds the survivors between the ledger dedup and
`add_jobs`, so a row reaches Mongo already carrying its vector. **Supersedes** "embedding is
decoupled from ingest, best-effort, off the write path" — the best-effort *contract* is kept, the
*decoupling* is not. **Status: Active.**

**Why it moved inline.** Nothing ordered the sweep before delivery: `deliverable_q` never checked
for a vector, so a job written at minute 0 and delivered at minute 5 reached the bot with none.
The bot does not fail on a missing vector — it silently drops the semantic signal (40% of the
match score) and renormalizes the other two, which raises the location weight and makes wrong-city
jobs score *higher*. Inline makes the ordering structural instead of a race.

**Why the wait was never worth it.** 48.6 jobs/s on one verified core. The largest burst ever
recorded (901 rows in one minute, prod, 2026-08-02) embeds in ~19 s idle and ~56 s while a source
tick is also running, against a 3-minute tick; p50 is 2 rows. Verified end-to-end on dev: 25 rows
ingested, 25 embedded before the write, real unit-norm 384-dim vectors, all distinct.

**Why the retry sweep went too (2026-08-10).** It was kept for one day at 15 minutes, then
deleted, because it could not do the job it appeared to do. The bot reads the vector when it
SCORES, which happens once, on the push; `delivered` is then set and the job is never pushed
again. A vector written after that push arrives after the only moment it could have mattered. The
sweep repaired the **data** and never the **outcome**, while reading like a safety net.

**What replaced it** is making the failure not happen: `preload()` at startup (an unloadable model
becomes one loud boot line instead of a quiet per-tick failure), `MAX_EMBED_CHARS` (a
source-controlled `job_summary` cannot make one row unbounded; the ceiling sits past bge-small's
own 512-token context so no vector changes), and one in-process retry (~20 ms).

**Embedding is a per-row loop (2026-08-10).** It used to hand the whole tick to the model in one
call, so a raise on row 500 of 901 discarded the 499 vectors already computed and all 901 shipped
with none. Every other stage already isolates per row — classify counts a malformed row and
continues, the write uses `ordered=False` — and embedding was the only one that did not. It is
free: the model was already doing one text per forward pass, so the only thing shared across rows
was the failure. Measured on one verified core: one call over the list 46.9 jobs/s vs one call
per row 47.4 jobs/s (per-row marginally faster; 901 jobs is 19.2 s either way).
`_MAX_CONSECUTIVE_FAILURES` (3) then stops the loop when the model is *down* rather than one row
being bad — otherwise per-row isolation would cost 1,802 doomed calls and a held pool worker, and
a quality problem would become an availability one. A success resets the counter, so scattered
bad rows never trip it.

**The two rules on failure, which pull opposite ways on purpose.** It must never delay or drop the
job — the row is written and pushed regardless, because a job scored on experience and location
alone beats a job that never arrives. And it must never be quiet — the row is marked
`embedding_status="failed"` (not `pending`: nothing is coming, and a status promising a retry is
how a silent hole reads as a queue), `feed_embed_failures_total` increments, and an admin alert
fires. **Honest cost:** such a row never gets a vector, which affects later corpus search and
click-personalisation, not the delivery that already happened. Observed rate: 0 rows on both
clusters.

**The RSS path has its own hook.** It bypasses `pipeline.ingest` (the discoverer calls `add_jobs`
directly), so `JobWorkerService._inline_embedding` embeds it in the same update that flips it to
`processed` — at the flip, not at discovery, because a freshly discovered row has no company,
location or summary yet.

### Embedding batch size is 1, not 16 — it is faster AND smaller, and there is no lock

**2026-08-10.** `_EMBED_BATCH` 16 → 1. **Supersedes** the note that called batch size "a memory
setting, not a speed setting" — half right, and it led to the wrong value.

**A measurement correction worth recording.** The first pass at this used
`SetProcessAffinityMask` without ctypes argtypes, which silently truncates the 64-bit process
handle and **fails**, returning 0 with the mask unchanged. Those "one core" numbers were 16-core
numbers. Re-measured with the mask read back and verified (128 real job texts, 1 ONNX thread, 5
interleaved reps, min of each; RSS in a fresh process per size):

| batch | jobs/s | peak RSS |
|---|---|---|
| **1** | **48.6** | 256 MB |
| 2 | 48.0 | 255 MB |
| 4 | 45.5 | 256 MB |
| 8 | 41.6 | 256 MB |
| 16 | 36.9 | 276 MB |
| 32 | 32.1 | 330 MB |
| 64 | 27.1 | 435 MB |

Monotonic on both axes, so there is nothing to trade off: on one core a bigger batch is slower
*and* heavier. The earlier fix (default 512 → 16, 852 MB → ~254 MB) moved the right way and
stopped short. Batching pays off when there are parallel compute units to fill; with one thread
there are none, and every sequence in a batch is padded to the longest in it (job texts run
84–263 chars). `batch_size` is still passed explicitly — fastembed's default is 256, the worst
setting measured.

**No lock.** A mutex was added on 2026-08-09 assuming concurrent inference would grow the arena,
then removed on 2026-08-10 after measuring it: 3 threads × 300 jobs on one core gave concurrent
18.6 s / 255 MB vs serialised 18.7 s / 255 MB — identical. It bought nothing while its waiters
each held one of the 5 shared blocking-pool workers for up to a minute.

**Concurrency is safe, and measured.** ONNX releases the GIL. During a 901-job burst a concurrent
source tick kept **67% of its solo CPU throughput** with no stall longer than **40 ms** — the
embed absorbs the contention (19 s → 56 s) and nothing else stalls.

### `published_time` is real-datetime-or-None
**Decision:** adapters normalize each source's date to a real datetime or `None` — never `now()`.
**Why:** a faked date poisons the freshness gate (an old job would look new and get pushed).
**Status: Active.**

---

## LinkedIn / the JobSpy tier

### Trade engineering is dropped, with a hard veto that outranks the bucket match

**2026-08-08.** Two changes to the shared classifier. `NON_TECH_RE` gained the trade disciplines
and `engineer(ing)?` on each; a new, small `HARD_NON_TECH_RE` is checked BEFORE the category
bucket. **Why the second one exists:** step 1 returns as soon as a CATEGORY_RULES keyword matches
the title, so "HVAC Application Engineer" was kept by `application engineer` and "quality engineer
electroplating" by `quality engineer` -- the veto never ran. Reordering the whole function would
let any soft non-tech word outrank a genuine tech title, which is the failure step-1-first was
designed to prevent, so the hard list is a scalpel: only words that cannot appear in a real
software title. **Why "pharma" and "biotech" are in NEITHER list:** a real "Software Engineer,
Pharma" exists and a domain veto would drop it; the cost is that "Manager QA(Biotech)" is still
kept, which is the right side to err on. **Validated** against 4,601 stored jobs from 8 sources:
11 changed, all correct drops, none newly kept, none re-bucketed, and 36 risky-but-real tech
titles all survived.

### A block cools one BOARD; only a transport error benches the phone

**2026-08-08.** `proxy_pool.report(..., site=...)` puts a BLOCKED verdict on a `(phone, board)`
pair instead of the device, and a per-board block no longer counts toward the device-wide failure
tally. **Why:** naukri.com and linkedin.com are different hosts keeping different counters, and
benching the device took a phone away from LinkedIn for a full hour over a Naukri refusal --
on two phones, half of LinkedIn's capacity for nothing. Naukri makes this urgent rather than
theoretical: its refusal is a cumulative per-IP volume limit, so it is the block most likely to
actually fire. A transport error stays device-wide, because a phone that cannot be reached cannot
be reached by anyone. `all_benched()` also stays device-wide, since the caller uses it to decide
whether to fall back to the boards that need no proxy at all.

### A voluntary hourly allowance per phone per board

**2026-08-08.** `Config.PROXY_SITE_HOURLY_CAP = {"naukri": 300}` rests a phone for one board once
it has spent that many requests in a rolling hour. **Why a ceiling rather than a recovery
strategy:** the block outlives the burst that caused it and clears only gradually -- an IP that
spent ~2,000 requests was still refused an hour later -- and a mobile IP cannot be rotated on
demand, it needs airplane mode on a phone somebody is using. So not reaching the limit is worth
much more than recovering from it. **Sizing:** production needs ~41 requests/hour/phone on two
phones (147 targets, polled every ~1.9h, ~1 request each) and trouble began above ~1,200/hour, so
300 is ~7x production headroom and ~4x below the observed wall. It counts REQUESTS, not targets,
because the caller reports once per target and a target may page several times. Boards with no
entry are uncapped: LinkedIn's limit is a burst limit and the pacer already handles it.

### Naukri's coverage is measured against a city feed, not the country feed

**2026-08-08.** The baseline for the coverage measurement is a keyword-less, department-less feed
scoped to ONE CITY. **Why city:** it is independent of what the job is, so it cannot correlate
with our title vocabulary or with the employer's department tag. **Why not country-wide:** Naukri
only sorts a result set it can hold -- a ~13k city feed is strictly monotonic by freshness while
the 669k country feed jumps 9.9h to 0.2h to 72.9h to 409h and repeats rows. The first attempt used
that feed and its 53% figure was discarded. **Result:** 182/190 = 95.8% (95% CI 92-98%), and all
8 misses are our own classifier's false positives, so of the real tech jobs in the sample we found
182 of 182.

### Naukri gets its own client too; only Indeed stays on python-jobspy

**2026-08-08.** Naukri's `jobapi/v3/search` gates on a single header, `nkparam`, which is
`base64(RSA_PKCS1v15("v0|<epoch_ms>|121_srp"))` against a 512-bit public key shipped in the page
bundle. python-jobspy sends a value captured in 2024, which is the entire reason every request
returned `406 recaptcha required` from every IP. **Why:** the 406 had been recorded as a captcha
wall and had already cost a headed Chromium, an xvfb dependency and a plan for a second server --
for a source that had never returned a single row. Minting the header costs ~50 microseconds.
**Verified:** 1,080 rows over 3 live ticks, 692 written, zero blocks, 100% with a banded
experience and 100% with a posting time.

### Naukri needs no second request, and no enrichment machinery

**2026-08-08.** The search row carries `createdDate` (exact epoch millis), `experienceText`,
`minimumExperience`/`maximumExperience`, the full `jobDescription`, salary and skills -- and
returns 100 rows per request against LinkedIn's 10. **Why this matters beyond cost:** the entire
second-stage apparatus LinkedIn required (`needs_detail`, a per-target detail budget,
`detail_status`, the 4-minute enrichment sweep, the 20-minute delivery grace period) is
unreachable from this source. `detail_status` is never set on a Naukri row, and the delivery
`$or` already tolerates the field being absent, which is why that clause was written that way.

### 406 means BLOCKED on Naukri, not BROKEN

**2026-08-08.** Reversed during implementation. The first version mapped 406 to BROKEN, reasoning
that with per-request minting a rejected token can only mean our own code is wrong. **Why it is
wrong:** after ~800 requests in 40 minutes the laptop IP began answering 406 to everything, while
proxy 1 and proxy 2 -- minting tokens from the same code in the same seconds -- both returned 200,
and the throttled IP still succeeded twice in ~45 attempts. A structurally invalid token cannot
succeed intermittently. BROKEN would have raised a false scraper-broken alert on the first busy
day. **The cost of the decision:** a genuine key rotation now presents as a permanently blocked
source rather than an alert; the distinguishing signal (every proxy failing at once and never
recovering) is recorded in known-issues, unwatched.

### Naukri runs one location, not twelve

**2026-08-08.** `locations_for("naukri")` returns `["India"]` while LinkedIn and Indeed keep all
12 cities. **Why:** the city split buys DEPTH on a board that returns few rows per query -- on
LinkedIn's 15, the country query cannot reach the city jobs below the cut. Naukri returns 100 and
pages by freshness, and the India-wide feed was measured to already contain **217 of 217** of
every city's fresh jobs across 3 terms x 6 cities. So this is coverage-neutral, which is what
separates it from the earlier mistake of shrinking the proxied matrix to fit a guessed capacity.
**What it bought:** 147 Naukri targets instead of 1,752. The proxied queue needs 15,192
fetches/day for a 3h sweep against a 24,480 ceiling; at 1,752 it needed 28,128 and did not fit.

### Naukri's coverage comes from a department sweep AND the keyword matrix

**2026-08-08.** Both paths run. **Why not just the departments:** Naukri's own
`functionAreaIdGid` is set by the employer, and a sweep of the four tech departments got 178 tech
jobs in 3 requests against the 146-term matrix's 249 in 146 -- but reading the true
`functionalArea` of 180 keyword-found tech jobs, only 75% carried one of those departments. The
rest sit in `Other` (never classified by the employer) or under `Consulting`, and `Other` is
unreachable by any filter. **Why not just the keywords:** the sweep found 8 jobs the matrix
missed. Union ~99% of the capture-recapture estimate, quoted as a floor because the two paths are
not independent.

### The headed-browser Naukri source was deleted, not disabled

**2026-08-08.** `src/adapters/naukri.py` and the `naukri` SourceSpec are gone, along with
`NAUKRI_ENABLED`, `NAUKRI_DELIVER` and `NAUKRI_HEADLESS`. **Why:** keeping both would fetch the
same board twice through the same phones -- the overlap §8 of the design doc had already flagged
-- and the browser path's only advantage was reaching an endpoint that plain HTTP now reaches
better. It also removes patchright and xvfb from Naukri's requirements entirely, which is what
took Naukri off the second server.

### LinkedIn has its own client; Indeed and Naukri stay on python-jobspy
**Status:** Active (2026-08-06). **Decision:** `sources/jobspy.py::native_fetcher_for` dispatches
LinkedIn to `sources/linkedin.py`; the queue, proxy pool, throttle, verdicts, tiering, metrics and
alerting are unchanged. **Why:** jobspy loses the posting date on ~98% of fresh LinkedIn jobs (it
matches only `job-search-card__listdate`, while anything inside ~24h carries
`...--new`), pages with `start += len(running_total)` so it never fetches whole ranges of
results, and costs 0.55s/row against 0.05s — almost all of it its own sleep. Indeed is
deliberately untouched: `indeed_raw.py` already reads the raw GraphQL payload, so a rewrite there
would gain nothing, and its remaining coarseness is Indeed's own data.

### There is deliberately NO fallback from our client to jobspy
**Status:** Active. **Decision:** a `LINKEDIN_NATIVE_CLIENT` switch was written and removed the
same day. **Why:** jobspy reads the *same* endpoint with the *same* card classes, so a markup
change or a refusal takes out both paths identically — it protects against nothing. And if it
ever fired it would keep returning rows and reporting `ok` while losing the date, which is a
quality loss hidden behind a healthy verdict. A broken parser must break loudly.

### Experience is BOUGHT with a second request, and the debt survives a failure
**Status:** Active (2026-08-07). **Decision:** the job description is fetched for every row whose
TITLE could not place the experience; rows that could not be reached carry `detail_status:
pending` and a 4-minute sweep settles them, with delivery holding them 20 minutes. **Why:** the
scorer reads an unknown experience as match-all, so the job goes to freshers and seniors alike.
Measured on identical code minutes apart: 85.0% banded on a healthy proxy, 65.3% on a benched
one. Decoupling makes freshness a property of the fetch and quality independent of the network.

### Proxy selection is latency-weighted; strict priority was removed
**Status:** Active (2026-08-07), supersedes "priority, never round-robin" for SELECTION only.
**Decision:** `choose` picks the healthy phone that can serve soonest — `(ready_by_pace, latency,
last_used)` — across every device. **Why:** priority pinned every request to phone 1 even when
phone 1 was the slow one; measured, that turned a 1.35h sweep into a 6.5h one. Latency is a
TIEBREAK, not a penalty: a phone's rate budget is set by the pace, so a slow device still adds a
full budget's throughput, and scoring it `+latency` starved an 8s phone completely.

### The pacer belongs with whatever the rate limit applies to
**Status:** Active. **Decision:** the per-phone pacer in `proxy_pool` is handed to the fetcher and
to the enrichment sweep, and fires before EVERY request. **Why:** this broke twice. A per-target
pacer let two concurrent targets emit ~80 req/min against a demonstrated-safe ~38; a per-sweep
pacer let enrichment run its own 37.5 req/min stream alongside the fetch tick's, through the same
device. LinkedIn limits an IP, so the interval lives with the phone.

### Search terms are per-site
**Status:** Active (2026-08-07). **Decision:** `EXTRA_TERMS[site]` on top of the shared
`CATEGORY_TERMS`; LinkedIn runs 146 terms, Indeed and Naukri 49. **Why:** a term's value is a
property of how that board indexes titles, and the LinkedIn probes were never run against Indeed.
Adding them everywhere is 324 more Indeed targets against a `hot` tier it must still serve.

### Validation runs preserve seen caches
**Status:** Active (2026-09-07). **Decision:** later-window calibration runs keep the durable
JobSpy/niche seen caches intact and run with delivery disabled. **Why:** clearing caches replays old
titles and can falsely inflate an allegedly unseen validation window. The 2026-09-07 run wrote 209
new jobs while ATS correctly wrote zero already-known jobs; novelty is evidence, not a target that
the harness manufactures.

## Observability & deploy

### Canonical wide events + `/metrics` pull server
**Decision:** one snake_case `event` per operation, `run_id` auto-injected; metrics via an
in-process `/metrics` pull server on :9109. **Why:** queryable events over log narration; a
long-lived process should be scraped. **Pushgateway rejected** (loses `up`/TTL). **Status: Active.**

### Cardinality law
**Decision:** metric/label and Loki index labels are bounded enums only — never `job_id`/`url`/
`company`/`user_id`. **Why:** unbounded labels explode series/stream counts. **Status: Active.**

### Grafana Alloy (host-native), replaced promtail
**Decision:** a host-native systemd Alloy reads container logs via the Docker API + scrapes :9109;
promtail retired. Setup is manual (merge config, `LOKI_*` env, docker-group, restart). **Status:
Active.** See [observability](./observability.md).

### Split alerting (app instant + Grafana backstop)
**Decision:** the app fires an instant alert on a circuit-breaker trip / Groq-key exhaustion;
Grafana's "no success in 3h" rule is the cross-run backstop; the query doc is the single source of
truth for ownership. **Why:** avoid double-paging. **Status: Active.**

### Production-branch deploy model
**Decision:** CI on all branches; deploy only on push to `production` (advanced by fast-forwarding
`main`); the box pulls a prebuilt arm64 image from GHCR; secrets self-hydrate from OCI Vault via
`OCI_SECRET_ID`. **Why:** explicit deployed-commit pointer; never build on the 1 GB box; no secrets
on disk. **Status: Active.** See [ci-cd-and-deploy](./ci-cd-and-deploy.md).

### Do not multiply queries to manufacture matcher validation rows
**Status:** Active (2026-09-07). **Decision:** when frozen V9 produced only 29 backend admissions
from the latest 1,236 unseen live-corpus jobs, use the existing offline external-title stress
corpus for the statistically sized blind matcher window. Keep the production query schedule and
seen caches unchanged. **Why:** query count controls supply discovery, not the number a quality
test wants; increasing cadence to force 35 admissions would waste OCI/proxy capacity and bias the
freshness boundary. External results cannot substitute for the later four-adapter live gate.

### Keep occupational inference downstream of the role-evidence contract
**Status:** Active research boundary (2026-09-08). **Decision:** the feed stores the bounded,
role-neutral source evidence but does not classify jobs into the bot's current picker roles and
does not call a user-conditioned verifier. The leading downstream experiment extracts one
free-text primary occupation per job/version, then embeds that phrase with Voyage 4. **Why:** this
reduced 640 pairwise cases to 95 target-free job extractions and 217 unique embedding inputs while
remaining open to new roles. The diagnostic matcher is not yet approved (weakest job-disjoint fold
precision 80.0%), so no query widening, delivery coupling, or production extraction worker is
authorized by this result. The feed-side runtime record (`open-vocabulary-role-matcher-runtime-2026-09-07.md`) was superseded by [the matcher feed contract](job-centric-matcher-feed-contract-2026-09-09.md) and removed on 2026-09-30 (it remains in git history); the model bake-off lives in the bot's `docs/open-vocabulary-role-matcher-research-2026-09-07.md`. No delivery
cap or quota is introduced.

### Bound release evidence by `added_at`, not the job's advertised age
**Date:** 2026-09-08. **Decision:** The delivery-disabled four-adapter comparator now exports an
exact UTC `added_at` window, recorded in its manifest. A production-path run fetched 3,074 raw rows
and wrote 555 new jobs: ATS 142, Workday 13, JobSpy 317, and niche 83; a later bounded niche tick
added 62. The combined export contains 617 jobs and pushed zero alerts. **Why:** advertised posting
dates are inconsistently available and irrelevant to a matcher-only prospective test, while
database insertion time gives a replayable boundary around the actual run. Existing seen caches
remain intact. A forced 25-board Workday diagnostic was stopped after roughly nine minutes of
source I/O and contributed no partial result; Workday evidence will accumulate through ordinary
bounded ticks. **Status:** Active test/export contract; production delivery unchanged.

Two later delivery-disabled five-board Workday ticks each completed in under five seconds and
returned valid empty batches. They were recorded as zero evidence, and no further boards were
forced. This preserves the decision that source cadence cannot be manipulated to satisfy a matcher
sample-size target.

### Use the production Workday catalog as a read-only validation snapshot
**Date:** 2026-09-08. **Decision:** On explicit founder request, the manual harness may project the
76 active production Workday catalog rows into a frozen test-only snapshot, seed them into the
local registry, and drain their 49 normalized endpoints in production-sized batches with delivery
disabled. Production Mongo remains read-only; job writes and embeddings remain in dev. Case-only
endpoint variants are kept together, and `DEV_WORKDAY_START_BATCH` provides a one-based resume
point. **Why:** this closes the previously under-sampled Workday matcher gate without widening
queries or changing production cadence. The run also exposed serial per-host description
enrichment as the dominant high-volume-board latency; it is not matcher request amplification.
The snapshot SHA-256 is
`49b8a8ba211b8fac9758c4ab76eade55f0ac97cb24b1fc172fe7ec461cb09eb4`.
All 76 rows received a real check: 55 finished `ok`, 19 valid-empty, and the two `dell/External`
case aliases failed as one unavailable endpoint. The resumed final seven batches fetched 1,053 raw
rows, deduplicated 1,051, wrote/embedded two dev jobs, and pushed zero. **Status:** Active test-only
contract; delivery and production data are unchanged.
## 2026-09-09 — Keep hosted matching on the bot; freeze the feed's role-neutral evidence contract

**Decision:** The feed provides title plus deterministic, bounded, target-free responsibility
evidence. Groq occupation-card extraction, Voyage-4 embeddings and Voyage rerank-3 run in the bot's
durable shadow queues. Discovery queries, slugs and legacy categories are never role labels. The
feed's inline BGE vector is transitional compatibility for the unchanged live path and will be
removed only in the coordinated approved cutover. **Why:** this keeps source ingestion bounded on
the 1 GB OCI machine, shares hosted work by unique job/intent content, and prevents a partial deploy
from muting delivery. The four-adapter dev smoke wrote 374 jobs and delivered 211 payloads to the
bot without transport failure. **Status:** evidence/API contract implemented; hosted matcher
delivery-disabled; see
[`job-centric-matcher-feed-contract-2026-09-09.md`](job-centric-matcher-feed-contract-2026-09-09.md).

## 2026-09-10 — Remove local semantic inference and cut over the feed contract

**Decision:** Delete the feed's BGE/fastembed implementation, ONNX dependencies, model-cache
volume, vector configuration/schema fields, startup preload, inline inference, and vector payload.
Persist deterministic bounded role evidence and submit it through the existing batched pusher to
the bot's durable enforced matcher. **Why:** the OCI server has 1 GB RAM / 1 OCPU / 2 GB swap and
the selected hosted pipeline already owns the semantic space. A second local encoder consumed
memory, duplicated responsibility, and could silently drift from the bot. The matcher remains
source-agnostic, so future niche/JobSpy query widening or adapters need no category update.
**Status:** Implemented and tested; not deployed. See
[`job-centric-matcher-feed-contract-2026-09-09.md`](job-centric-matcher-feed-contract-2026-09-09.md).

## 2026-09-10 — Accept the four-adapter development wiring proof

**Decision:** Treat valid-empty ATS/Workday ticks, the productive JobSpy tick, the recovered Niche
tick, 25 accepted real bot payloads, and one controlled positive delivered through development
Telegram as an operational proof—not a coverage or accuracy estimate. **Why:** empty source ticks
are valid observations, forcing cadence would bias the source system, and accuracy already belongs
to frozen human review. The final feed and bot suites passed 2,252 and 1,247 tests. **Status:**
Development accepted; not deployed.

## 2026-09-21 — Persist maintenance cadence and publish provider-first queue truth

**Decision:** Store every periodic maintenance boundary, retry, and fenced lease in the registry
SQLite database. APScheduler owns only one 30-second pump and cannot reset six-hour/daily clocks
on deployment. Build one exact bounded-label snapshot across board, listing, detail, scan, and
maintenance queues; preserve the last complete metric set when a read fails and explicitly publish
disabled providers. **Why:** process-relative interval jobs can be starved indefinitely by frequent
restarts, while adapter-level success hides a failed sibling provider and incremental gauges retain
vanished labels. Empty success, blocked/no-attempt, partial work, and typed failures must remain
distinct. **Status:** Implemented and tested; not deployed. See
[`durable-maintenance-and-provider-observability.md`](durable-maintenance-and-provider-observability.md).

## 2026-09-26 — Release-soak fixes: unblock the ATS lane, correct age metrics, log every error cause

**Decision:** Fix three problems the release soak found, all judged by one rule: a job must reach
users as soon as possible after it is posted, and no stage may hold work back without a strong
reason.

1. **ATS lane starved.** An Ashby board reserved the whole 32 MiB decoded budget, so it could start
   only when no other unit held any bytes. While it waited it sat at the head of the ATS lane, so
   every other ATS vendor waited too, and cold recovery released boards in `_id` order, so the first
   ~3,900 due boards were all Ashby. The soak measured 7 ATS units in 34 minutes (about 35-40
   boards/hour against more than 1,000/hour of demand). Now an Ashby visit reserves 8 MiB
   (`DISPATCH_ASHBY_DECODED_BYTES`), which is also its hard decoded limit, and the stream charges
   only what it keeps in memory (peak buffer plus retained India rows), so the memory-safety intent
   is kept. A unit short of bytes waits beside its lane and the lane keeps claiming work; after 2 s
   the oldest waiter gets bytes held free for it, so a large unit cannot starve. Cold recovery
   interleaves vendors. The backlog log reports the boards a unit actually claimed, counts only
   unleased due boards, and warns at most once a minute per kind.
2. **Oldest-age metrics wrong.** The snapshot used a hand-copied list of four terminal detail states
   and missed the three real completion states, so finished rows looked runnable and drove "oldest
   due age". It now uses `detail_work.TERMINAL`. The soak monitor summed per-lane age gauges (16,120
   s was 14 lanes added together); it now takes the worst lane.
3. **Errors without a cause.** A degraded dispatcher unit counted as `status="error"` in
   `feed_source_runs_total` while source health did not call it a failure, and nothing logged why.
   Now it counts as `status="partial"`, and every unit that is not a success logs one
   `dispatcher_unit_degraded` WARNING with lane, provider, target id, failure kind, HTTP status or
   exception class, and a short message. Workday keeps the HTTP status and exception class in its
   fetch result, board-page retry rows and logs; detail items keep `last_retry_error` after success.

**Not decided here:** the Wellfound role lane has almost no spare capacity (about 20-24 role pages
per hour against about 21.5 needed; 508 pending after a cold start). The 30-second start gap is a
fixed safety envelope for a DataDome-protected site with no production transport soak yet, so it
was not changed. The numbers and options are in
[`continuous-source-dispatcher.md`](continuous-source-dispatcher.md); this is a founder decision.

**Why:** the byte budget, lane order and recovery order together turned one vendor's memory estimate
into hours of delay for every ATS vendor; the metrics and logs made the soak harder to read than the
system really was. **Status:** Implemented and tested (feed suite 2,513 passed); not deployed.

## 2026-09-30 — Listing memory to SQLite, `seen_jobs` merged, 2-day jobs, archive to Object Storage

**Measured.** Atlas M0 bills uncompressed data plus indexes. It blocked writes at 524 MB on
2026-09-29, while the compressed size read 348 MB, so the capacity alert (which read the
compressed size) never warned. On that day the feed stored ~16,000-18,000 jobs and saw ~100,000
new listings. At that rate 7 days of jobs (~525 MB) or 60 days of `source_listings` (>1 GB) cannot
fit.

**Decided (founder):** stay on M0; jobs expire after 2 days (~150 MB); the listing memory moves to
SQLite on the OCI volume; every fetched listing is archived to OCI Object Storage.

**Done.**
1. `source_listings` → SQLite `listing_memory` with slim rows (32-byte keys, hashed material
   fields). Stored listings are kept 60 days after the last sighting; never-stored listings 7 days.
2. `seen_jobs` merged into it. It had been keyed by `source_listing_key` since 2026-09-20 and only
   `last_delivery_eligible_at` was read. The old explanation ("company + title, cross-site") was
   the pre-2026-09-20 design and is superseded.
3. **Bug fixed:** a listing written first by the detail path (or whose job write failed) became a
   `material_revision` of a job that did not exist, so it was never stored. 849 listings on
   2026-09-29. Such a row is now new; a row first REJECTED keeps the age-laundering rule.
4. Archive: hourly gzip JSON Lines per source, uploaded after the hour closes, deduplicated by
   content, fail-open, capped on disk (`ARCHIVE_ENABLED`, OFF by default). Daily SQLite backup
   to the same bucket (`LISTING_BACKUP_ENABLED`, ON by default). Bucket name and namespace are
   constants, not secrets.
5. Capacity alert reads `dataSize`; rate threshold 15k → 30k/day for the 2-day window.
6. Dropped two unused legacy `jobs` indexes (`status_1_processing_started_at_1`, `location_1`).

**Why:** the only way to stay on the free tier without losing data. **Status:** implemented, tests
written, not yet run or deployed. See [listing memory and archive](listing-memory-and-archive.md).

## 2026-10-01 — CPU and disk attribution (measurement only)

**Observed:** from ~08:00 UTC on 2026-09-30 the host showed constant disk reads (400-800 IO/s),
iowait and higher CPU; steal stayed high since the 2026-09-28 release (7-day mean 12.2%, max 63%).
Host graphs cannot say which work costs the CPU.

**Done:** per-lane thread-CPU counters (fetch vs ingest), archive CPU, SQLite operation timing,
DB/WAL sizes and a 5-minute `resource_snapshot` log that also reports swap-in/out, major page
faults and the process's own disk reads. No behaviour change.

**Rejected after measurement (2026-10-02):** an in-memory map for the archive, a 6-hour write
throttle for listing memory and a larger SQLite cache. A two-day simulation at twice the estimated
volume put the whole archive at about 1% of one core, so those changes solved a cost that is not
there, and two of them cost RAM on a box that is short of it.

**Not decided here:** whether to lower the dispatcher's pace to reduce total CPU (and so steal).
**Status:** implemented and tested; not deployed.

## 2026-10-02 — The archive keeps every fetched row; one content hash, no listing state

**Decided (founder):** the archive is a product of its own: a complete corpus of job data for
analytics and resale. Whatever a source hands to our code is archived. Cleaning is done later,
when the data is used; it is not the feed's job.

**Found (code audit).** Archive version 1 was fed from `pipeline.ingest` and from the ATS and
Workday India gates, so it never saw: Indeed and Naukri rows older than the window or already in
the seen-cache, LinkedIn cards past the depth budget or whose detail never completed, ATS and
Workday listings waiting for a detail page, rows with blank fields, and the RSS path.

**Done.**
1. The hooks moved to the fetch layer (`src/sources/*`, `src/discovery/discoverer.py`): every
   row of every response, before any filter. The original vendor item is stored (record v2,
   prefix `archive/v2`). The pipeline's verdict is no longer stored.
2. One dedup rule for every platform: a hash of source + company + title + location +
   experience + description, remembered 14 days (`archive_hashes`, replacing `archive_seen`).
3. **Rejected (founder):** tracking a listing's identity, "changed", "last seen" or "gone". Our
   coverage of a platform is partial and aggregators re-list jobs under new ids, so that state
   could not be kept accurate. Ids and URLs are not in the hash.
4. Rows whose disk write failed wait in a bounded retry buffer; an admin alert fires after 6
   hours of failed uploads; the spool cap is 2 GB (was 512 MB).
5. **File windows (founder, 2026-10-03):** one file per source per 8 hours instead of per hour
   (`ARCHIVE_FILE_HOURS`). About 1,400 uploads per month instead of about 10,000, and larger
   files. Rows wait on the server's disk for up to 8 hours. Files above 8 MiB are uploaded
   from disk, not from memory. Leftover version 1 spool files go up once under `archive/v1/`.
6. **WAL (founder, 2026-10-03):** keep `journal_size_limit` (64 MiB), no forced checkpoint. The
   WAL stays near 4.5 MB in normal work; a forced hourly checkpoint held the ingest lock and
   could wait up to 30 s for the daily backup's read.

**Measured:** hashing costs 61 microseconds per row (about 61 s of CPU per million rows per day).
The content-only hash merges about 1% of list rows (same company, title and location, different
vendor id). On Internshala the card is parsed only when it is not stored yet, so the seen-cache
saving (3 ms against 115 ms per page) is kept.

**Why:** the corpus is the product; a filter or a "smart" change tracker at fetch time can only
lose data. **Status:** implemented and tested; not deployed. See
[listing memory and archive](listing-memory-and-archive.md).

## 2026-10-03 — Oracle Recruiting Cloud is an ATS fetcher (`oc`), not a registry kind

**Context.** PR #36 (2026-09-03) built Oracle as its own registry kind, like Workday: its own
table, adapter and `ORACLE_ENABLED` / `ORACLE_DELIVER` switches. Its reason was that a board is
a (host, site number) pair. The PR predates the dispatcher, so the code could not run on `main`.

**Measured (2026-10-02, live: Oracle, JPMorgan Chase, EXL).**
1. The listing ignores the site number. No site, a retired site and a site that does not exist
   return the same rows. A board is one host, so one string addresses it.
2. The PR resolved a per-tenant location id from the facet list. That list holds only the most
   common locations: on Oracle's own tenant it has 18 entries and India is not one of them. The
   PR then read the board unscoped with a 3-page cap (600 of 2,229 rows). `location=India` in
   the finder gives the same totals as the facet id on every tenant, with no lookup.
3. The 3-page cap cut EXL's 2,234 India rows to 600.
4. The listing has a calendar date and no description; the detail has the description.
5. No endpoint answers a conditional request with `304`.

**Decided (founder).** Oracle is the ATS fetcher `oc` with board id `oc:{host}`. It reuses the
ATS lane, the leases, the paged board scans, the detail queue and the archive hook. A registry
kind of its own would have changed about 15 files, including the dispatcher, for an identity
that the measurement shows is not real. There is no separate Oracle switch and no extra delivery
gate: like every ATS platform it runs when `ATS_INGESTER_ENABLED` is on and its boards are in
the catalog, and it delivers when `ATS_DELIVER` is on.

**Also fixed while porting.** The experience parser read "a minimum of 15 years of education"
(school years, a standard line in Indian BPO postings) as 15 years of experience: 2 of 30 live
EXL postings.

**Superseded — do not revive:** the `oracle_boards` table and `OracleAdapter`; the per-tenant
facet lookup; a fixed page budget per board; the tech-only title gate in the Oracle adapter.

**Status:** implemented and tested; not deployed; no Oracle board is in the catalog yet. See
[sources and adapters](sources-and-adapters.md#oracle-recruiting-cloud-oc).

## 2026-10-03 — A list row with no date may buy one detail request; iCIMS is the fetcher `ic`

**Context.** The ATS adapter bought a detail request only for an India row that the list
already proved fresh. iCIMS (and classic SuccessFactors) have no date in the list; the date is
on the job page. Under the old rule such a platform could never store a job. PR #36 worked
around it by fetching every job page inside the fetcher, up to a fixed budget per visit.

**Decided (founder, 2026-10-03).** An India row with no list date may buy ONE detail request
to learn its date. This is the rule Workday already uses. In the adapter it is the
`date_from_detail` flag of a row's `_detail_spec`:

- only an India-eligible row with a native id and no list date qualifies;
- the request is bought once: detail work is keyed by the listing, and a finished unit is not
  queued again on later visits;
- a `stale_hint` from the list (a "3 weeks ago" label) saves the request;
- the debt gets a 48-hour deadline, the widest window a fresh row could still have, so a
  failing request is not retried for ever;
- the pipeline then decides from the job page's date: fresh is stored and delivered, stale and
  dateless are dropped. Rows with a list date behave exactly as before.

**Measured for iCIMS (2026-10-03, 15 live tenants).** Plain `urllib` is refused by the TLS
handshake. `searchLocation=India` is a real country filter. Card fields move with the tenant's
theme, and 3 of 12 tenants use a location label that a fixed label list does not find. One of
three India tenants has a `datePosted` that iCIMS generates (request time minus two years). In
a sample of 120 live tenants, 2 had India jobs.

**Superseded — do not revive:** fetching job pages inside the list fetcher with a per-visit
budget; the tech-only title gate inside `fetch_icims`; treating `datePosted` as a date without
checking that it is stable.

**Status:** implemented and tested; not deployed; no iCIMS board is in the catalog yet. See
[sources and adapters](sources-and-adapters.md#icims-ic).

## 2026-10-03 — Taleo is the fetcher `tl`, and its board is a zone AND a career section

**Context.** PR #36 built Taleo with the zone as the slug (`cu`). It found the career section
by trying `2, 1, 3, 4, 5, 6` and took the first one with a `portal` code. It sent the minimal
body `{"pageNo": N}` with the header `tz: GMT+05:30`, read the whole board with an 8-page cap,
and had no description step.

**Measured (2026-10-03, six live zones).**
1. The section name is the customer's own: `1`, `2`, `ext` and `ex` were all seen. A sweep of
   digits does not find `worleyparsons/ext`, and a zone can have two public sections. So the
   board id is `tl:{zone}/{section}`, found by a discovery tool, not guessed.
2. The `tz` header decides the rendered date. The same row reads `Oct 2, 2026` with
   `GMT+00:00` and `Oct 3, 2026` with `GMT+05:30`. The PR parsed the `GMT+05:30` text as a UTC
   date, so a job posted after 18:30 UTC was dated one day in the future.
3. The full search body works when all three filter lists are present. With it, India is a
   LOCATION facet value with a per-zone id (Hyatt: 409 India rows of 3,387). The PR read the
   board unscoped: 8 pages are 200 rows.
4. `totalCount` is larger than the number of rows (155 stated, 142 shown), so the PR's stop
   rule "rows seen >= total" is never true; its walk ended on the page cap or an empty page.
5. Two of six zones have no date column and one has no location column. The job page has the
   date and the description.
6. A zone keeps the row list of a page for about five minutes and the key ignores the page
   size. A page asked by another client with `pageSize: 100` is then given to a plain request
   of the same page number: other rows, and the rows that belong there are in no page.
   Found because a probe of ours with `pageSize: 100` made the next scan count 216 rows for a
   board of 142.
7. No endpoint answers a conditional request with `304`.

**Decided.** Taleo is the ATS fetcher `tl`, one page per dispatcher unit, scoped by the zone's
own India facet id, dates in UTC, description (and the date, where the list has none) from the
job page under the `date_from_detail` rule above. The walk ends on the page arithmetic alone.
The fetcher never sends `pageSize`, and a page with more rows than the size it states is asked
again and then fails as `transient`; it is never counted.

**Also fixed while porting (shared code).** `board_scans._finalize` took the outcome of the
LAST page as the outcome of the board. A walk that ends on an empty page was recorded as
`empty` although earlier pages held rows. This is Taleo's normal case, and on `main` it was
already true for a Lever board whose row count is a multiple of its page size. The board is
now `empty` only when no page of the generation held a row.

**Superseded — do not revive:** the zone alone as the slug and the digit sweep for the
section; `tz: GMT+05:30`; the body `{"pageNo": N}` with an unscoped read and a page cap;
ending the walk on the row count or on a short or empty page; sending `pageSize`.

**Status:** implemented and tested; not deployed; no Taleo board is in the catalog yet. See
[sources and adapters](sources-and-adapters.md#oracle-taleo-enterprise-tl).

## 2026-10-03 — Trakstar Hire is the fetcher `tk`; its date is in the RSS feed

**Context.** PR #36 built Trakstar from the careers page (`?limit=100&p=N`) and recorded that
the platform publishes no posting date anywhere, so every row would be stored and never
delivered. Asked how to handle a dateless platform, the founder decided: look harder for a real
date first; only if there is none, use the date the feed first sees a job.

**Measured (2026-10-03).** The careers page links a "Jobs RSS Feed" (`/jobfeeds/{slug}`). On
every tenant read it holds the whole board in one request (the page shows at most 100), a
`pubDate` on every item (11,947 of 11,947), the city, state and country, and the full
description. `pubDate` equals the job page's JSON-LD `datePosted`, which the PR also missed: the
job page does have JSON-LD. The date is an India calendar date for every tenant. No 304.

**Decided.** Trakstar is the inline ATS fetcher `tk`, read from the feed: one request per board,
no detail request, the 48-hour day policy on the date as written. The first-seen date is not
needed and was not built.

**Superseded — do not revive:** reading the careers page with `limit` and `p`; "Trakstar has no
date"; storing Trakstar rows as never deliverable.

**Status:** implemented and tested; not deployed; no Trakstar board is in the catalog yet. See
[sources and adapters](sources-and-adapters.md#trakstar-hire-tk).

## 2026-10-03 — HireBridge is the fetcher `hb`; its date is in a JSON API

**Context.** PR #36 built HireBridge from the HTML list page (`v3/jobs/list.aspx`, through
curl_cffi as `chrome120`) and recorded that it publishes no posting date on the list or the job
page. Under the founder's rule for dateless platforms (look harder first; a first-seen date only
if there is none), the Wayback index of `hirebridge.com` was searched for other addresses.

**Measured (2026-10-03).** The newer career centre reads `hbapi.hirebridge.com/careercenter/v2/
GetJobListings?cid=N`. Plain HTTP works. Every row has `createdate`, `publicdate` and
`modifydate`, a country code, a remote flag and the description. `publicdate` is never earlier
than `createdate`. An unknown company id answers an empty list. No 304.

**Decided.** HireBridge is the inline ATS fetcher `hb`, read from the API in one request per
board, dated by `publicdate` under the 48-hour day policy. No first-seen date was needed.

**Superseded — do not revive:** reading `v3/jobs/list.aspx` and the location group headers;
the curl_cffi profile rule for this platform; "HireBridge has no date".

**Status:** implemented and tested; not deployed; no HireBridge board is in the catalog yet.
See [sources and adapters](sources-and-adapters.md#hirebridge-hb).

## 2026-10-09 — Infrastructure audit; one page for unfinished work; older docs archived

**Context.** The bot was suspended on 2026-10-06 at a limit nobody was watching (Render, 5 GB of
outbound bandwidth per month). The founder asked whether the feed has limits of the same kind
before more boards and platforms are added, and for one place that lists everything unfinished.

**Measured (2026-10-08 and 2026-10-09).** The server is x86_64 with 2 vCPUs and 1 GB of RAM
(Oracle's Always Free AMD micro shape), not ARM as these docs said. Over 7 days 29.5% of the CPU
time was steal and 24.3% was waiting for the disk. The disk is 84% used. MongoDB holds 368.8 MB
of 512 MB. The full table and the queries are in [infrastructure-limits](infrastructure-limits.md).

**Found while measuring.** Since the restart of 2026-10-08 18:08 UTC the maintenance lane was
starved by `registry_snapshot`: it takes 40 to 50 seconds, is due every 60 seconds, and has the
highest priority, so it took almost every tick. In 15 hours the archive upload ran twice and the
daily listing-memory backup not at all. No archive row and no job was lost. The fix is PR #52.
See [pending-work-and-risks](pending-work-and-risks.md#1-the-maintenance-lane-can-starve-after-a-restart).

**Decided.**

- [infrastructure-limits](infrastructure-limits.md) holds every limit and its measured usage.
  Measure again before adding boards or platforms.
- [pending-work-and-risks](pending-work-and-risks.md) is the only list of unfinished work:
  risks, to-do, proposals, deferred work. `next-steps.md` was merged into it. `known-issues.md`
  was archived after its open items were moved.
- Design history moved to [archive/](archive/README.md): the JobSpy tier design, the LinkedIn
  client record, the multi-domain expansion plan, the source-pacing analysis.
- The server facts were corrected in `AGENTS.md`, [architecture](architecture.md) and
  [ci-cd-and-deploy](ci-cd-and-deploy.md). The deploy doc now also states the real CI triggers,
  the real health gate, and that a Vault change needs a restart.

**Superseded — do not revive:** "OCI 1 GB ARM box"; "the deploy builds an arm64 image";
`docs/next-steps.md` and `docs/known-issues.md` as places to record open work.

**Status:** documentation only. No behaviour change.

## 2026-10-09 — A maintenance task that is 10 minutes late goes first

**Context.** The maintenance lane runs one task per 30-second tick, picked by priority, and skips
a tick while a task runs. `registry_snapshot` has priority 0, is due every 60 seconds, and takes
40 to 50 seconds on the production server. After the restart of 2026-10-08 18:08 UTC the next
free tick found it due again every time.

**Measured.** In the 15 hours after that restart the snapshot ran 57 times per hour (30 before)
and all other tasks together about 5 times per hour (38 before). The archive upload ran twice
instead of 180 times; the hourly listing-memory purge and the daily listing-memory backup did not
run. Replayed with the real schedule code and a fake clock: a start 5 seconds after the
snapshot's boundary gives 1,440 snapshot runs per day and 0 runs of every other task; a start at
20 seconds is fine; with a 45-second snapshot, 30 of the 60 possible start seconds starve the
lane. The restart of 2026-10-09 10:06 UTC did not cure it.

**Decided.** `claim()` in `src/registry/maintenance.py` takes a task that has been due for
10 minutes first, the one that has waited longest first. While nothing is that late, the order is
unchanged. In the replay nothing starts more than 16 minutes late.

**Not decided here.** The snapshot still takes 45 of every 60 seconds. Making it cheaper or less
frequent is a separate decision
([pending-work-and-risks](pending-work-and-risks.md#c-make-the-registry-snapshot-cheaper-or-less-frequent)).

**Status:** implemented, tested and merged to `main`; production verification is still required.

## 2026-10-10 — Bound terminal work history; make phone recovery lease-safe

**Context.** The one-minute registry snapshot grew from 2.7 seconds over about 43,000 work rows
on 28 September to 40–50 seconds over about 429,000 rows on 8 October. Four per-sweep tables kept
terminal generations and pages forever even though the useful result had already been copied to
the recurring root. Separately, all three mobile phones stopped serving LinkedIn and Naukri after
being benched on 28–29 September. Candidate inspection claimed recovery probes for phones it did
not select, and the code ignored the recovery lease after a missing result, leaving durable
`half_open` state forever across restarts.

**Decided.** Keep two days of terminal scan and board-scan history, then delete it in bounded
500-row-per-table passes once a minute. Delete children only under a terminal generation and
parents only after all children are gone. Never purge active-sweep rows or `detail_work`. Count
`dead` scan pages as terminal in the operational snapshot.

Phone candidate inspection is read-only. After choosing one phone, atomically reserve only its
device and board-route recovery scopes. An abandoned probe is claimable after two minutes. Every
reported outcome ends its probes: success closes them; a board refusal closes the reachable
device and opens only that route; a transport failure opens the device. Repeated failed device
probes rest for 5, 10, then at most 15 minutes, reset by success. Publish the bounded circuit state
per phone, alert once after 30 minutes with no confirmed phone, and alert once on recovery.

**Status:** implemented and tested; not yet verified against production SQLite or the real phones.

## 2026-10-15 — Tighten high-traffic delivery and bound registry CPU work

**Context.** The feed's promise is to surface useful jobs while they are still early. LinkedIn,
Indeed and Naukri were retaining a 24-hour delivery window even though application traffic rises
quickly. Separately, known Internshala pages still paid for a full HTML DOM, known-expired detail
debts could reach route selection, terminal registry history had reached about 429,000 rows, and
the exact operational snapshot still ran every minute.

**Decided.** Use a 12-hour delivery window for LinkedIn, Indeed and Naukri. Preserve Naukri's
source-activity basis, LinkedIn's one-hour uncertainty reduction, and the existing 48-hour
calendar-day policy for ATS/platform sources. Persist one `deliverable_until`; clamp the temporary
pre-v3 Mongo and LinkedIn-detail backlog while it drains.

Scan Internshala card links from raw HTML first. Construct the established BeautifulSoup DOM once
only when an archive-unseen or listing-unseen card needs fields; any ambiguous scan returns to the
old full parser. Preserve archive-before-filter behavior.

Keep two days of terminal registry history, then run cleanup every six hours in separately
committed 500-row batches, stopping at 20,000 rows or five seconds. A disposable 400,000-row
SQLite benchmark removed 20,000 rows in 3.72 seconds. Run the exact registry snapshot every five
minutes and treat 12 minutes without a successful snapshot as stale. Project each detail debt's
authoritative delivery deadline into an indexed SQLite integer and close known-expired work before
proxy selection or rate admission; unknown deadlines remain eligible for evidence collection.

**Status:** implemented and regression-tested on the feature branch; production verification is
required after merge and deploy.
