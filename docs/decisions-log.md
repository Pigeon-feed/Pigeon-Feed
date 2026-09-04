# Decisions log

A running record of the major design decisions, each with a **Status**. Entries marked
**Superseded** describe designs that were tried and replaced — **do not revive them**. Entries
marked **Active** describe how the code works today.

---

## Filtering & quality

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

## Platform expansion (2026-08-29)

### An adapter is per identity+scheduling SHAPE, not per vendor
**Decision:** a new platform is a **fetcher** inside the ATS adapter when one unit of work is
addressed by a single slug; it gets its **own registry kind** only when the identity is a
multi-part coordinate; and it becomes a `listing_targets` row when the unit is a listing page
rather than a company board. **Why:** thirteen platforms now share one adapter and one switch,
so the marginal platform costs a function and six registrations instead of a subsystem. The
seam that makes this work is the `{code}:{slug}` board id — the moment a platform cannot fit
its identity in that one string, sharing the table means smuggling a compound key through a
`slug` column, and the honest cost is a new kind. **Status: Active.** See
[sources-and-adapters](./sources-and-adapters.md#adding-a-platform-which-shape-does-it-need).

### Oracle Recruiting Cloud is its own kind, not an ATS fetcher
**Decision:** ORC gets `oracle_boards`, `OracleAdapter` and `ORACLE_ENABLED`/`ORACLE_DELIVER`,
mirroring Workday. **Why:** a board is a (pod host, career-site number) pair. **What it buys:**
the listing carries a real `PostedDate` on every row (180/180 measured), pages 200 at a time
with a reliable `TotalJobsCount`, and accepts a **server-side India facet** that took one tenant
from 2,237 postings to 167 — the SmartRecruiters `country=in` win again. `keyword=India` is NOT
that filter; it is full-text and returns Singapore and Nashville. **Status: Active.**

### The ORC location facet id is resolved per tenant, never hardcoded
**Decision (correcting the entry above, 2026-09-03):** `resolve_location_id()` reads each
tenant's India facet id from its own `locationsFacet` and caches it per process; a tenant with
no matching node falls back to an unscoped fetch filtered client-side. **Why:** the id shipped
as a single constant on the evidence of ONE tenant. Measured across 8 live tenants, that id
returns 0 rows on the other 7 — they do not share Oracle's geography keys. **The failure mode
is why this matters:** a wrong id does not error, it returns an empty board, which is recorded
as `ok, india_count=0` — a clean health record — so every ORC tenant but one would have ticked
through probation and parked on the 7-day dormant cadence with nothing in the logs. Caught
before the platform was ever enabled, by testing a second tenant. **Status: Active.**

### iCIMS, SuccessFactors and Trakstar Hire join the ATS fetcher set
**Decision:** three slug-shaped platforms added as fetchers (`ic`, `sf`, `tk`). None publishes a
date on its listing: iCIMS and SF keep it on the job page (two-step, budgeted, spent only on
rows that already pass India+tech), and Trakstar publishes none at all. **Status: Active.**

### Trakstar Hire ships knowingly undeliverable rather than faking a date
**Decision:** every Trakstar row is written with `published=None` — corpus-only, never delivered
— and the platform is declared in `ATS_DATELESS`. **Why:** no public surface carries a posting
date, and the one date-shaped field that exists (`sitemap.xml`'s `<lastmod>`) is a fixed
`2017-03-07` on every job. Stamping `now()` or trusting that lastmod would poison the freshness
gate, which is guardrail #4. The recall is still worth having: these are live reqs at India tech
companies (chargebee, browserstack, capillary, mindtickle, zeta, darwinbox) the feed otherwise
misses entirely. **Status: Active.** Revisit the moment a real date is found.

### SuccessFactors reads the title from the LISTING, not the job page (2026-09-03)
**Decision:** title and url come from the CSB tile (`jobTitle-link`, universal markup); the
detail GET is best-effort enrichment for date/location/experience, and a tenant that publishes
no date yields `published=None` rows plus a `no_dates` log line rather than nothing. Page size
is learned from page 1 rather than assumed, and SF gets its own shallow page cap because its
listing is recency-ordered. **Why:** tested on a second tenant. SAP publishes full microdata and
25 tiles a page; Bayer publishes `description` only — no date anywhere — and 10 tiles a page.
Reading the title from the detail page dropped every Bayer row as title-less (a live site looked
empty), and a hardcoded page size of 25 truncated it after 10 postings. Both failures were
silent. **Status: Active.** Corrects the original entry above.

### iCIMS parses the accessibility label, not the layout (2026-09-03)
**Decision:** the listing location is matched on iCIMS's screen-reader `field-label`, not on a
layout class; `_icims_location()` resolves the country positionally so `APJ-IN-Remote` is India
and `US-IN-Indianapolis` is not; placeholder address parts (`UNAVAILABLE`) and bare country
codes are normalised before a detail location replaces a listing one; and the board is scoped
server-side with `searchLocation`. **Why:** a third tenant rendered its location in a different
place, which returned `""`, which fails `is_india` — dropping every posting on a healthy-looking
board. And on the one tenant with real India roles, the detail address was worse than the
listing's, so buying the date cost the job. **Status: Active.** The gate itself was NOT relaxed:
accepting a bare `IN` would swallow Indiana, which is the airport-code bug family.

### Trakstar paginates invisibly (2026-09-04)
**Decision:** the Trakstar walk requests `?limit=100&p=N` and pages until no new ids, rather
than issuing one GET. **Why:** the careers page renders 25 openings with no pagination control
of any kind, so a single request looks complete — while one live tenant's own header read "43
Openings". A 42% silent loss on that board. Audited across 9 live tenants; the card markup
itself needed no change, which makes Trakstar the only one of the four new platforms with no
theme-dependent field. **Status: Active.**

### ORC discovery: harvest hosts, then ask each tenant for its sites (2026-09-04)
**Decision:** a dedicated `tools/oracle_discover.py` rather than an `ats_prober.py` platform.
Hosts come from the Wayback CDX index per host family; sites come from ORC's own
`recruitingCESites`; one board is seeded per HOST. **Why:** ORC has no slug to probe and a pod
code cannot be derived from a company name, so the prober's shape does not apply — and guessing
pods is ~457k hosts per region. The site list does not need guessing because the API publishes
it, which is strictly better than the Workday prober's hand-written site-name sweep. One board
per host because three sites on one tenant returned byte-identical requisitions: the site is
branding, not scope. **Status: Active.**

### Taleo built: zone slug, columns read by name (2026-09-04)
**Decision:** `slug` is the ZONE; the career-section number and `portal` code are derived from
it and cached, so Taleo stays slug-shaped rather than earning its own kind. Row columns are read
by the indices Taleo NAMES (`linkedColumn`, `locationsColumns`), and the date -- the one column
it does not name -- is FOUND by parsing rather than indexed. **Why:** `column` is the career
section's configured column list, so its order is someone's configuration; only one zone was
reachable to develop against, and a positional guess from one tenant is what cost a bug on
SuccessFactors, iCIMS and HireBridge. Taleo publishes a real posting date (200/200 measured), so
unlike Trakstar and HireBridge its jobs are deliverable. **Open:** zone discovery -- codes are
opaque and assigned, so zones must come from a crawl like ORC's hosts. **Status: Active.**

### A dateless source can suppress a deliverable one — fixed (2026-09-04)
**Decision:** the `seen_jobs` ledger records whether the row that claimed a key could ever be
delivered (`dateless`), and a row carrying a date may take a key held by a dateless one. The
rescue is narrow: the flag is rewritten on every record so the override happens ONCE, a dated
row still suppresses a later dateless one (nothing is lost — it was undeliverable), and two
dateless rows still dedup against each other. That last property is also why a dateless row
still WRITES a ledger entry rather than skipping it: `ingest` embeds SURVIVORS, not inserts, so
a dateless board with no entry would re-survive and re-embed its whole board on every poll.

**The finding it fixes.** `dedup_key` is company+title, deliberately cross-board, and the
`seen_jobs` ledger drops any key seen within `LEDGER_GAP_DAYS` (21). Measured: a dateless
Trakstar/HireBridge row ingested on day 1 claims the ledger key, and the SAME job arriving from
LinkedIn on day 2 **with** a posting date is dropped as a repost and never delivered. So a
platform that publishes no date is not merely "corpus-only" — where another source also carries
the job, it is net-negative. **Status: Active.** With the fix in place a dateless platform is once again
merely corpus-only rather than net-negative, so seeding `tk` and `hb` is now a plain
cost/benefit call rather than a trade against the aggregator tier.

### Taleo is reachable — the documented request body was the problem (2026-09-04)
**Correction.** Taleo was recorded as a session-bound POST API with a version-varying schema,
because the documented body returns `400 An Error Occurred in TEE`. A MINIMAL body
(`{"pageNo": 1}`) returns 200 with a real `requisitionList`, and the endpoint is not
fingerprint-gated — six profiles get identical responses. The payload carries a real posting
date, `totalCount` pagination and stable job ids, which makes it a better candidate than either
dateless platform already built. Not built yet: `column` is a positionally-indexed array whose
order is career-section configuration (the SuccessFactors/iCIMS trap), and zone discovery is a
CDX problem like ORC's. **Status: Active — built as `tl`.**

### HireBridge was not blocked — one TLS profile was (2026-09-04)
**Correction to the entry below.** HireBridge was recorded as IP-blocked because every request
returned a "Blocked" page, including from curl_cffi. Only ONE impersonation profile had been
tried: `chrome124`, because that is what iCIMS requires — and it is the single profile HireBridge
refuses. `chrome120`, `firefox133`, `safari17_0` and `edge101` all get the real page from the
same IP in the same second. **Check several fingerprints before calling a host blocked.**
`CFFI_PROFILE` now maps platform to profile and sessions are cached per profile, so the two
platforms cannot share one. HireBridge is built as `hb`: numeric `cid` slug, no pagination, no
posting date anywhere (so `ATS_DATELESS`), location parsed from a group header whose class
differs by tenant. **Status: Active.**

### HireBridge, Taleo and micro1 investigated and NOT built
**Decision:** no fetcher for any of the three. *(HireBridge was later found to be reachable and
IS built — see the correction above; the reasoning below stood only while the payload was
genuinely unseen.)* Taleo's job list is a session-bound POST API behind an
unguessable 3-part identity, and Oracle is migrating that fleet to ORC — which is now built, so
the migration path is the answer. micro1 is a gated marketplace with no public listing surface at
all. **Why record a non-decision:** without it the same week of probing gets repeated. **Status:
Active.** Full evidence in [platform-candidates](./platform-candidates.md).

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
