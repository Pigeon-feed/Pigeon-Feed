# Multi-domain source expansion plan

> **Archived on 2026-10-09. History only.** This page does not describe the feed as it runs today. The plan is built or overtaken. Current behaviour: [coverage-backbones](../coverage-backbones.md). Unfinished work is tracked in [pending-work-and-risks](../pending-work-and-risks.md).

**Status:** Phase 2 plus discovery-comparator code-complete locally; repeated shadow evidence pending; not deployed  
**Accepted:** 2026-09-05  
**Scope:** widening ATS, Workday, niche, and JobSpy so matching calibration and testing use the
same source mix the eventual product will serve

This is the feed-side companion to
[`bot/docs/personalization-implementation-plan.md`](https://github.com/Pigeon-feed/pigeon-bot-service/blob/main/docs/archive/personalization-implementation-plan.md).
Query widening is Phase 2 of that plan and happens before final role calibration.

Calibration confidence is counted by distinct normalized `(role, title)`, not raw job rows.
Finding the same title through several companies or adapters is useful overlap and coverage
telemetry, but it is not independent evidence for the bot's title-only precision model. Widening
is therefore evaluated on marginal unique titles and role supply as well as total jobs.

## Implementation checkpoint — 2026-09-05

The local implementation now includes:

- versioned, site-specific JobSpy queries and source-native niche probes;
- warm-registry add/update/retire reconciliation with a same-version fingerprint guard;
- an explicit small probe-fetch lane so discovery cannot starve behind mature targets;
- Workday pagination to the reported end condition with a safety rail;
- raw/normalized field and retrieval-query provenance through feed storage and bot payloads;
- `tools/export_calibration_corpus.py`, which emits a deduplicated JSONL corpus plus a versioned,
  checksummed coverage manifest and refuses a missing adapter family by default.
- `tools/compare_discovery_coverage.py`, an explicit-`--execute`, delivery-disabled comparator
  that calls fetch-only source functions and cannot import Mongo, the pipeline, the bot, or
  Telegram;
- comparator-only broad targets for Indeed, LinkedIn, Naukri, Internshala, Cutshort, and Unstop;
  they are deliberately absent from production `seed_specs`;
- a native Indeed GraphQL client using `sort: DATE`, precise source dates/locations, explicit
  platform-cap reporting, and the existing JobSpy source contract;
- Naukri `dept:all` discovery over every department exposed by the live facet, with page-level
  tolerance for promoted old rows; and generic Internshala/Cutshort root support;
- an initial residual policy that keeps the established technology queries first. Non-tech
  residuals are added only when broad-path misses prove a need.

The latest cross-repository local gate is green: **2,259 feed tests and 1,027 bot tests**. Q2 query precision,
Q3 real queue headroom, and Q4 live role supply still require a development/shadow collection.
They are operational evidence gates and are not represented as complete merely because fixtures
cover all four families. No delivery or production deployment was performed.

The bot's current hybrid-v3 research model was trained from every title in the 2026-09-05 frozen
2,976-job corpus. That snapshot is therefore exhausted for independent algorithm validation even
though it remains useful for deterministic regression tests. The next feed handoff must be a new
delivery-disabled four-adapter export with a frozen manifest, retrieval provenance, and global
job/title exclusion against all three earlier review passes. Provisional thresholds are fitted
only from those pre-validation labels and tested unchanged on the fresh blind set. A threshold
first discovered from fresh labels is only post-hoc and still needs later confirmation.
Re-fetching the old snapshot or finding the same normalized titles through a different adapter
does not create new title-only calibration evidence.

A second delivery-disabled four-adapter production-path run is now complete. It fetched 3,047 raw
rows, parsed 3,034, wrote 540 unique rows, and embedded all 540 with zero malformed/scam or
embedding failures. Delivery was disabled before configuration/import, so none of this batch was
eligible for Telegram. Per source:

| Source | Raw fetched | Written | Fetch time | Operational note |
|---|---:|---:|---:|---|
| ATS | 2,241 | 81 | 58.8 s | 2,160 duplicates in a warm registry; all 81 unique rows embedded. |
| Workday | 264 | 44 | 272.3 s | Pagination is correct, but network time dominates and remains a Q3 cadence constraint. |
| JobSpy | 468 | 351 | 79.8 s across two ticks | Indeed, LinkedIn, and Naukri all returned data; proxy 3 failed four times and was benched, while proxies 1 and 2 carried the successful work. |
| niche | 74 | 64 | 47.2 s | One bounded tick covered Cutshort, Unstop, and Internshala; 24/25 Cutshort detail dates resolved and one unresolvable listing retired. |

The subsequent strict 72-hour development export contains 1,029 deduplicated current-contract jobs
with all four families present. Its frozen path is
`temp_files/calibration-corpus-2026-09-05-fresh-four-adapter-v2-test-only.jsonl` and SHA-256 is
`4699e68ba1a4998bed2b9b83b18afbed0d6b3d2194039381421939b9cddcc56c`. Global exclusion against
the bot's three prior review passes leaves 372 unseen jobs for the next independent precision
validation. This validates Q4 handoff mechanics; it does not prove Q3 steady-state queue headroom
or complete LinkedIn/platform coverage.

One delivery-disabled live smoke comparison is now recorded, but is not a retirement decision:
Indeed's India-wide DATE-sorted broad path returned 200 unique jobs in two requests; the first
three established tech queries contributed 46 additional unique jobs in three requests, with
zero overlap in that bounded top-200 sample. The broad path reached the requested sample depth,
not Indeed's platform cap. This is evidence for the accepted **broad + tech residual** shape and
against deleting tech queries now. Repeat comparable windows before promotion.

Two bounded Internshala comparisons point the same way. In a 48-hour window, two generic jobs
pages exposed 11 unique fresh jobs while three established tech job slugs added 32; two generic
internship pages exposed 31 while three tech internship slugs added 78. These shallow samples do
not measure full-root coverage, especially for the unordered jobs tree. They do prove that generic
roots cannot replace the tech slugs at their current depth. Two configured mobile proxies were
offline during the first LinkedIn attempt, so that attempt was invalid rather than recorded as
zero coverage.

After the proxies returned, bounded LinkedIn and Naukri comparisons were completed. LinkedIn's
Bengaluru broad path returned 50 jobs in six search requests; three tech queries contributed 23
additional unique jobs in seven search requests, and the broad path captured 20.7% of the tech
query union. Naukri's all-department path returned 200 jobs in three requests; `dept:tech` plus
two tech keywords contributed 75 additional unique fresh jobs in three requests, with 21.1%
capture. These figures support **broad + residual**, not broad-only.

A repeat through configured proxy 2 produced the same decision: Naukri's 200-job broad sample
needed three requests and three tech residuals added 75 unique jobs in three more; LinkedIn's
50-job broad sample needed six search requests and three residuals added 18 unique jobs in six
more. On LinkedIn the residual marginal sequence was 10, 7, then 1 unique job. This is the
capacity rule in concrete form: keep the high-yield residuals hot, rotate weaker residuals at a
lower cadence, and retire only after repeated weak windows. The second proxy is usable but was
intermittent during the production-path harness; a third configured proxy failed three times and
was automatically benched. Proxy presence is therefore not counted as capacity until requests
succeed.

LinkedIn also showed why discovery and enrichment budgets must be separate: 49 of 50 broad cards
needed a detail request for applicability fields. The comparator now disables those detail calls
and reports the obligation; production still enriches genuinely new jobs under its bounded detail
budget after the seen cache. Residual validation is rotated in small batches using
`--residual-offset` plus `--residual-limit`, rather than sweeping the entire matrix at once.

The Naukri run exposed and fixed a stale-posting hazard. `createdDate` is a refresh/promotion clock
for some rows: the saved fixture itself pairs job ID date `141125` with an August 2026
`createdDate`. Original publication now comes from the DDMMYY prefix of the stable job ID when it
is older; `createdDate` is retained as `source_refreshed_at`. Freshness uses the original clock, so
a first-seen promoted old listing cannot masquerade as a new job.

### Development production-path checkpoint — 2026-09-05

`tests/manual_tests/dev_run_once.py ats,workday,niche,jobspy 2` ran with development delivery
explicitly enabled and the bot health preflight passing. The four source paths produced 1,987 raw
rows, 1,881 parsed candidates, 810 Mongo writes, and 811 current embeddings. There were no
embedding failures and no malformed/scam drops. Per-source wall time and output were:

| Source | Raw fetched | Written | Wall time | Operational note |
|---|---:|---:|---:|---|
| ATS | 971 | 2 | 57 s | The warm registry deduplicated almost the entire pull. |
| Workday | 197 | 162 | 286 s | Correct, but one two-board tick monopolized the harness for nearly five minutes; this is a Q3 capacity finding. |
| JobSpy | 430 | 399 | 116 s | Two bounded ticks ran eight targets total, not the full 245-target queue. |
| niche | 389 | 247 | 82 s | One 25-target tick covered Cutshort, Unstop, and Internshala. |

The inline pusher posted and received successful bot responses for 248 fresh jobs, but the bot
reported zero personalized matches because both development users failed the new versioned
`matching_ready` contract. This verifies transport and fail-closed safety, not personalized
delivery. The manual harness now reports inline accepted/matched/enqueued counts separately from
the retry sweep so this distinction cannot be hidden by one `delivered` number.

A strict 24-hour calibration export correctly refused to run because it contained no current ATS
row. A production-valid seven-day export contained 630 current-contract embedded jobs across all
four families and produced a 2,582-row, 71-role review queue. Representation was uneven (ATS 2,
Workday 15, JobSpy 393, niche 220), leaving six healthcare/hospitality roles below the fitter's
30-label minimum.

For role-matching tests only, `export_calibration_corpus.py --target dev --ignore-freshness
--offline-reembed` now selects every processed titled job and recomputes the current title-only
vector in the local export. The flag is rejected for prod; it does not write Mongo, alter a source
date, or relax delivery freshness, and the manifest is explicitly `test_only`. That 2026-09-05
export contains 2,976 jobs: ATS 1,861, JobSpy 489, niche 464, and Workday 162. The resulting
2,786-row review queue covers all 71 roles with at least 30 distinct rows per role and scores every
pair successfully. Three subsequent review cycles exhausted much of this frozen snapshot's unseen
title supply. After founder adjudication of 20 explicit policy conflicts, the globally
job/title-disjoint v3 top-tail review still has 11 of 36 previously supply-supported roles with no
labelled positive, and the precision candidate validates 0 role thresholds. These results prove
that another “final” test cannot be mined honestly from the same snapshot. The next
admission candidate needs a newly collected ATS + Workday + niche + JobSpy corpus, with the
coverage planner prioritising measured role gaps rather than manufacturing positives from old
titles. Human-reviewed calibration approval is still incomplete. The queue default is ten rows per
stratum: the old five-row default could produce at
most 20 labels per role while the fitter required 30, making the default workflow impossible.

## Discovery-backbone research checkpoint — 2026-09-05

**Status:** live read-only feasibility probes complete; no production target has been changed.

The first widening implementation deliberately added conservative role probes, but continuing to
multiply roles by locations is not the intended steady-state architecture. Query count is also not
the right cost unit: one broad target may require many pages, while one narrow target may cost one
request. The scheduler must optimize requests and wall-clock time per marginal fresh unique job.

The candidate steady-state design is therefore:

```text
broad, source-native discovery backbone
        +
small residual query set proven to find jobs absent from the backbone
        +
low-rate candidate probes that automatically earn promotion or retirement
```

Role assignment remains a downstream job-title/model decision. A broad feed, department ID, slug,
or residual keyword is retrieval provenance and never a job-role label.

### Live feasibility evidence

These probes called the public read surfaces directly, did not write Mongo/SQLite, and did not
invoke bot delivery:

| Platform | Broad/native discovery result | Consequence |
|---|---|---|
| LinkedIn | A blank-keyword Bengaluru target returned 50 jobs from six newest-first pages inside a six-hour window. | Keywordless city feeds are a viable backbone candidate. They remain capped/ranked search surfaces, so current keywords stay until overlap and cap-hit measurements exist. |
| Indeed | A blank-keyword India search returned 1,000 rows across domains, but python-jobspy hard-codes `sort: RELEVANCE`; rows included old `datePublished` values despite the six-hour `dateOnIndeed` filter. A direct GraphQL probe confirmed `sort: DATE` is accepted while `DATE_POSTED` and `RECENCY` are rejected. | A broad Indeed backbone requires a small native client with date ordering; the existing library path is not safe for completeness/freshness. |
| Naukri | A blank keyword returned no usable feed. One combined current-tech-department target returned 138 fresh jobs in two pages. A combined department-ID range `1..50` returned a mixed-domain newest-first page and a reported population of 127,594 without failover; unknown IDs were safely ignored. | Use one or a few department partitions, including `Other`, and page by a freshness/high-water mark. Keep only residual keywords that prove department misses. |
| Internshala | `/jobs/` and `/internships/` each returned 50 mixed-domain cards; their page-2 roots returned 40 more. | Two generic roots can replace most role/category slugs if full-depth, freshness, and overlap validation passes. Jobs are not recency-ordered; internships are. |
| Unstop | Existing public feeds already enumerate mixed-domain jobs and internships without role queries. | Keep as a native broad backbone. |
| Cutshort | `/jobs` exposed only nine job-shaped rows in `__NEXT_DATA__`; the existing SSR surface does not expose a complete pageable root. | Keep a bounded set of platform-native high-level slugs. Treat Cutshort as supplemental rather than requiring every role from this one source. |
| ATS / Workday | Existing adapters enumerate the jobs on each discovered board/tenant without role queries. | Coverage growth comes from discovering more employers and proving pagination, not role keywords. |

### Proposed source shape

1. **LinkedIn:** keywordless newest-first feeds partitioned by measured geography (major-city
   coverage plus a separately tested India/remote path). Stop at a durable timestamp/seen-ID
   watermark. Split further only when a feed repeatedly reaches the platform's result/depth cap.
2. **Indeed:** a native date-sorted cursor client. Start country-wide and introduce geography or
   other platform-native partitions only when the cursor/result cap is observed. Do not infer
   freshness from python-jobspy's relevance-ordered output.
3. **Naukri:** all published department IDs ORed into one query, or a few mutually exclusive
   department groups if one result set grows beyond a safe incremental depth. Include `Other`.
   Protect the walk from promoted/out-of-order rows by stopping only after page-level watermark
   evidence, not after the first old row.
4. **Internshala:** generic jobs and internships roots. Continuously rotate the unordered jobs
   pages; keep only the fresh front of the ordered internships tree hot.
5. **Unstop:** retain the existing full feeds.
6. **Cutshort:** retain only verified, high-level slugs with useful marginal yield until a real
   pageable/API enumeration surface is found.

This is union coverage, not a requirement that every platform independently yield every role.
Forcing healthcare, teaching, and legal queries onto a platform with no meaningful supply wastes
cadence without increasing the corpus. Every enabled role must be reachable from the union, and
important roles should have more than one independent source where supply exists.

### Coverage comparison and retirement rule

For one frozen site/location/time window:

```text
B = unique jobs found by broad/native backbone targets
Q = unique jobs found by the current keyword/slug matrix

backbone capture = |B ∩ Q| / |Q|
query residual   = |Q - B| / |Q|
query marginal   = |Q_i - (B ∪ retained queries)| / request_cost(Q_i)
```

Keep a residual query only when it repeatedly contributes relevant fresh unique jobs absent from
the backbone. Put new candidates in the reserved probe lane. Promote, slow, or retire them using
versioned evidence; never delete the whole matrix from one sample.

The comparison must report per platform and downstream canonical role:

- fresh unique jobs and cross-path overlap;
- requests, pages, wall-clock time, refusal rate, and queue lag;
- cap/depth hits and oldest row reached;
- residual fresh unique jobs per query and per request;
- roles present only in the residual path or missing from both paths;
- precision of a blind sample, with retrieval query hidden from the reviewer.

### Exit gate before replacing production targets

- The broad path runs for several comparable windows without exceeding the source's cap.
- Queue p95 lag remains inside the agreed freshness objective on the OCI 1-OCPU/1-GB host.
- Every removed query has negligible repeated residual yield, not merely one empty poll.
- Every role supplied by the old matrix remains supplied by the union or is explicitly marked
  zero-supply/unsupported.
- Failure and block rates do not worsen, and the target migration preserves warm-registry state.
- A versioned rollback can restore the former matrix without rebuilding the registry.

Until these gates pass, the broad targets are calibration experiments, not production
replacements.

Downstream checkpoint: bot Phases 6–8 now freeze this adapter/retrieval provenance in
`delivery-event/v2` and the encrypted five-day archive, add stratified adjacent-role exploration,
and provide a disabled-by-default learned ordering layer. Retrieval query remains provenance, never
a relevance label. Feed behavior and delivery membership are unchanged by those bot-only phases.

Phase 9 rollout tooling is also code-complete locally: all behavior-changing bot modes are fenced
to an explicit cohort, old/new admission disagreements survive in the encrypted archive, and every
served role must pass manual overall and first-five review. This does not complete Q2–Q5: the live
four-family corpus and its reviewed evidence still have to be collected before any threshold or
rollout is approved.

---

## Non-negotiable contracts

1. Categories stay deleted. Retrieval queries may discover jobs; they never classify or reject
   them.
2. All real Indian roles returned by a source survive ingestion unless an independent scam,
   freshness, duplicate, or source-integrity rule rejects them.
3. All four live adapter families must contribute to the calibration/replay corpus before final
   thresholds are chosen.
4. Widening first runs with personalized delivery disabled. It must not expose users to an
   unfinished matcher.
5. A vectorless job is stored for recovery/audit if useful, but it is not eligible for personalized
   Telegram delivery until embedding succeeds or a validated semantic fallback exists.
6. Unknown job type remains `unknown`; adapters do not manufacture `full_time`.
7. Query origin is provenance, not semantic ground truth.
8. Capacity is allocated by marginal unique yield and unmet role supply, not by multiplying every
   role by every location on every source.

## Current coverage, honestly stated

| Adapter family | Current role behavior | Gap before calibration |
|---|---|---|
| ATS | No role filter after the India gate | “All roles accepted” is not complete board coverage; measure role yield and pagination per ATS family. |
| Workday | No role predicate; pagination follows the reported end with a safety rail | Board/tenant discovery and the observed 286-second two-board tick still need coverage and capacity evidence. |
| Niche / Unstop | Mixed-domain public feed | Measure role yield and retain source provenance. |
| Niche / Cutshort | Tech/skill-oriented seeded slugs | Add reviewed non-tech source-native slugs where the platform has supply. |
| Niche / Internshala | Tech-oriented job/internship slug lists | Add non-tech slugs and account for full-depth cost on listings not sorted by freshness. |
| JobSpy / Indeed | Tech-centric shared terms | Add site-specific role queries; do not assume a term useful on another site is useful here. |
| JobSpy / LinkedIn | Expanded but still technology-centric terms | Add measured role vocabulary within proxy capacity. |
| JobSpy / Naukri | Technology keywords plus `dept:tech` | Use relevant native department/function taxonomies and role queries, still at one India location unless measurement changes that decision. |

## Capacity constraint

The current default matrix is approximately 588 Indeed targets, 1,752 LinkedIn targets, and 147
Naukri targets. At the configured two-hour floor and current two-minute proxied tick, the proxied
matrix consumes roughly 22,788 polls/day against a theoretical maximum near 24,480 before retries,
detail calls, throttling, blocks, and timeboxing: about 7% headroom.

Each new shared term adds 12 LinkedIn locations plus one Naukri India target: approximately 156
required proxied polls/day. Fifty naive shared terms add about 7,800 polls/day and overrun the
current system. Internshala categories can be similarly expensive because an unsorted listing may
require a full page walk.

Therefore query widening requires scheduling and reconciliation work, not just larger constants.

---

## Target query record

Every scheduled query target needs stable metadata:

```text
target_id
adapter_family
site_or_platform
canonical_role_id
domain_id
query_kind              # keyword, slug, department, country feed, board feed
query_value
location_strategy       # India, remote, or a measured city expansion
vocabulary_version
state                   # probe, established, saturated, retired
created_at / retired_at
last_polled_at / next_poll_at
request_count / failure_count
fresh_rows / unique_rows / duplicate_rows
marginal_unique_yield
role_precision_sample
queue_lag
```

The job record/payload should retain `retrieval_target_id` and query version for coverage analysis.
The matcher must never treat that value as the job's role label.

## Reconciliation

JobSpy currently seeds only when its target table is empty. Adding code terms to a warm production
registry therefore does nothing, and removed terms remain scheduled. Implement fingerprinted,
idempotent reconcile semantics similar to the ATS/Workday catalog flow:

- add new targets without resetting existing schedule history;
- retire targets removed from the accepted vocabulary;
- preserve health, pacing, and yield for unchanged targets;
- reactivate a retired target only through a versioned decision;
- guard against a truncated/partially written vocabulary snapshot;
- expose added/retired/unchanged counts in logs and metrics.

## Source-specific widening

### ATS

- Keep the India gate and no role filter.
- Measure fresh unique role yield by ATS family and board.
- Verify pagination/completeness for each transport instead of equating no filter with full
  coverage.
- Use role coverage as scheduler observability, never as an ingest gate.

### Workday

- Paginate until the reported total/end condition or a documented safety rail, not a fixed first
  60 assumed complete.
- Measure marginal unique yield by page and tenant so huge low-yield tenants do not starve others.
- Keep role-agnostic `searchText` unless a tenant demonstrably requires different discovery.

### Niche

- Treat Unstop, Cutshort, and Internshala as separate coverage/cost surfaces.
- Enumerate reviewed non-tech Cutshort and Internshala slugs from the live platforms.
- Start every new slug as a probe and inspect precision/yield before promotion.
- Retain the depth-first behavior required by listings that are not recency sorted, but include
  page cost in scheduling.
- Do not extrapolate Unstop's broad coverage to the other niche platforms.

### JobSpy sites

- Maintain site-specific terms; do not restore one universal vocabulary.
- Probe country-level or board-native taxonomy targets first.
- Add city multiplication only after it demonstrates incremental unique coverage.
- Prefer Naukri department/function sweeps when they recover a role more cheaply than keywords,
  then use keywords for taxonomy gaps.
- Preserve a small source-exploration share for roles with no current subscriber so demand-only
  scheduling does not permanently freeze future coverage.

## Scheduling objective

Do not freeze a permanent formula before observing expanded traffic. The scheduler should rank
due work from bounded, interpretable components:

- unmet fresh supply for enabled/proposed roles;
- active-user demand, as one input rather than the only input;
- recent marginal unique jobs per request;
- freshness and current queue lag;
- request/detail/proxy cost;
- failure/block health;
- a minimum probe allocation for unsupported roles and new vocabulary.

Promote useful probes, slow saturated targets, and retire persistently misleading targets through
explicit versioned state changes. Log every transition.

---

## Feed-to-bot job contract required for calibration

Each job used for matching/evaluation needs:

- stable job ID/dedup key and source;
- raw and normalized title;
- real posting time or `None` with freshness eligibility kept explicit;
- normalized location plus raw value and provenance;
- job type with `value`, `source`, and `confidence`; unknown remains unknown;
- experience range with source/confidence;
- embedding bytes, embedding status, model version, and embedded-text version;
- retrieval target/query ID and vocabulary version;
- enough description/skill evidence to evaluate ambiguous titles without contaminating the title
  embedding.

The delivery payload may remain tolerant of additions, but these fields must be available from the
shared job document when the bot makes its decision.

## Coverage and quality reports

Report by canonical role and source/platform:

- fresh unique jobs/day;
- proportion with valid current embeddings;
- title/job-type/location/experience provenance completeness;
- marginal unique yield per request and page;
- duplicate and cross-source overlap rate;
- query precision from reviewed samples;
- queue lag and effective poll interval;
- zero-supply roles;
- jobs lost to pagination/safety rails.

Never report “all-role coverage” merely because an adapter lacks a role filter.

---

## Implementation sequence

### Q0 — inventory and baseline

- Snapshot current target counts, capacity, effective intervals, yield, and source overlap.
- Produce a role-by-source coverage table from the current corpus.
- Freeze a vocabulary and query-target version.

**Exit:** the baseline is reproducible and every number names its time window/environment.

### Q1 — correctness before expansion

- Add embedding status/model version and field provenance.
- Preserve unknown job type.
- Add JobSpy target reconciliation and retirement.
- Remove the fixed Workday 60-row completeness assumption.

**Exit:** new vocabulary reaches a warm registry, removed vocabulary retires safely, and malformed
semantic/job-type data cannot masquerade as valid input.

### Q2 — controlled role probes

- Draft site/platform-specific role queries and slugs from the proposed canonical roles.
- Run country/native-taxonomy probes with delivery off.
- Review samples and record role precision, yield, cost, and overlap.

**Exit:** every query is promoted, revised, or retired on recorded evidence.

### Q2A — broad-backbone comparator (implemented; repeated evidence pending)

- Run broad/native and current residual paths over the same source, location, and time window.
- Start residual ordering with established technology queries because current users are mostly
  technical; do not interpret query text as the returned job's role.
- Record overlap, broad-only and residual-only jobs, marginal yield per request, wall time,
  refusal/failover state, requested-depth hits, and true platform-cap hits.
- Treat a broken/blocked/proxy-error path as an invalid measurement, never as zero coverage.
- Keep broad targets outside production seeding until repeated comparisons and queue headroom pass.

Example, from `feed/`:

```powershell
.\.venv\Scripts\python.exe tools\compare_discovery_coverage.py `
  --path indeed --hours 6 --broad-results 1000 --residual-limit 12 `
  --output temp_files\coverage-indeed.json --execute
```

LinkedIn and Naukri additionally require `--proxy-url` unless `--allow-direct` is explicitly
chosen. `--residual-limit 0` runs broad-only; `-1` runs every established tech residual. Use
`--residual-offset N --residual-limit K` to rotate a bounded batch across repeated windows.

### Q3 — capacity-aware expansion

- Promote useful targets under scheduler budgets.
- Add city variants only where they add unique fresh jobs.
- Verify queue lag and freshness under failure/retry conditions.

**Exit:** the full matrix stays within the agreed freshness SLA with operational headroom.

### Q4 — combined calibration corpus

- Export fresh, deduplicated jobs from ATS, Workday, every niche platform, and every JobSpy site.
- Stratify title-role benchmark samples by source and hard-negative type.
- Mark roles with inadequate supply as unsupported rather than inventing matches.

**Exit:** all four adapter families are represented and the bot's Phase 3 benchmark can begin.

**2026-09-05 checkpoint:** the four-adapter delivery-disabled corpus has now supported four bot
review passes. The adjudicated development pool contains 8,621 distinct labelled role/title pairs
after global role/title deduplication, with ATS, Workday, niche, and JobSpy represented. The frozen
bot candidate's leave-one-family-out AP is 0.8881 ATS, 0.8928 Workday, 0.9140 niche, and 0.8223
JobSpy. These are precision-model diagnostics, not proof of platform completeness. The next supply
run should prioritize fresh high-score candidates for roles that still lack a pre-validation
threshold while retaining broad coverage and delivery-disabled provenance.
The stored 2026-09-05 pool has been exhausted after global job/title exclusion; its only 25 unused
pairs are low-score negative controls. The next useful handoff therefore requires a later live
window with new identities, not another resample of the same corpus.

**Later 2026-09-05 bounded probe:** delivery stayed disabled and caches were preserved. Forced ATS
and Workday boards answered successfully but produced no new rows. JobSpy wrote 11 Naukri rows;
LinkedIn returned only cached identities and Indeed returned no rows, while two configured proxies
were benched, so the JobSpy observation is incomplete. The initial Niche failure was proven to be a
test-sandbox proxy artifact: direct one-page probes returned 30 Unstop, 50 Cutshort, and 50
Internshala rows. The real bounded rerun completed 25/25 targets, fetched 83 rows, wrote and embedded
41 unique jobs, and dropped zero malformed or scam rows.

The founder-approved 24-hour matching-test export contains 583 current-embedding jobs (ATS 2,
Workday 1, Niche 124, JobSpy 456), with no required family missing. Its path is
`temp_files/calibration-corpus-2026-09-05-post-four-adapter-24h-v1-test-only.jsonl` and SHA-256 is
`b4f4f09b193575816c2394f55f5b66dac37adf96096e745310811a3ad8bce259`. This proves the four-family
contract and supplies new diagnostic titles; the severe family imbalance means it does not by
itself prove representative calibration coverage.

**Description-evidence gap found during scoped role adjudication (2026-09-06):** all 583 exported
rows have empty `job_summary` and no persisted description field. Several sources already read job
descriptions transiently for experience extraction, but `RawJob.extra` is discarded by `to_schema`.
Therefore the bot can honestly implement direct title admission and explicit compatible-role rules,
but it cannot yet resolve a `context_required` title such as “Application Development Internship”
or “Junior HR Internship.” Do not infer those duties from the title. Before enabling the context
path, design a bounded, source-provenance-bearing description-evidence field, measure Atlas/payload
cost, collect human labels against that evidence, and calibrate the path independently. This is a
membership-evidence requirement, not a request to add description text to the existing title
embedding.

**2026-09-06 scheduler and frozen-v5 collection:** the bounded niche queue now interleaves vendors
inside each tick. This prevents one unhealthy Cutshort backlog from consuming every slot and making
healthy Unstop/Internshala supply invisible. A live delivery-disabled verification attempted 25/25
targets successfully (Cutshort 9, Internshala 8, Unstop 8), fetched 440 raw rows, and wrote/embedded
390 unique jobs. The separate Cutshort detail lane resolved 21 and retired four; no delivery,
malformed drop, scam drop, or embedding failure occurred. The manual harness also scopes niche
cache reset/due checks to niche rows, so it no longer mutates or waits on JobSpy queue state.

The manual JobSpy harness had a calibration-only ordering defect: after forcing targets due, it
walked India-wide queries alphabetically, placing cross-domain probes before established tech
residuals. It now orders India-wide established targets first and probes second while continuing to
interleave platforms. Production `next_poll_at` scheduling is unchanged. Two six-tick,
delivery-disabled diagnostics wrote 294 jobs from the original ordering and 167 from the corrected
tech-first ordering. Proxy 1 stayed healthy; proxies 2 and 3 repeatedly failed and were benched, and
the adaptive throttle reduced proxied work to 25% while Indeed continued directly.

The founder-authorized all-ages matching-test export after these runs contains 2,303
current-embedding jobs and all four source families. After excluding every development job ID and
v5-normalized title, the independent candidate pool is JobSpy 315, niche 258, Workday 39, ATS 0.
Therefore source operation is four-family, but the current final-validation evidence is only
three-family; a later unseen ATS window is still required for a literal four-family final claim.

**2026-09-06 downstream calibration result:** the 120-row frozen-v5 boundary review found no
admitted false positive, but rejected v5 for insufficient evidence and unacceptable recall. It
also corrected the modeling target: user recommendation intents overlap, so explicit full-stack
work may be relevant to backend intent even when full-stack is the strongest competing role. The
bot's offline v6 candidate removes exclusive cross-role suppression and materially improves
cross-validated and every adapter-family holdout score, but remains disabled pending a later
fixed-threshold review.

The current 2,303-job corpus is exhausted for that approval test. After excluding all development
identities, zero remaining backend or broad software/full-stack pairs clear v6's provisional
thresholds. This is a supply/time-boundary issue, not permission to lower the bar or relabel old
titles. Q5 must collect a genuinely later window with new titles, and it must include unseen ATS
evidence if the release is to claim four-family validation. The bot selector now supports
`--min-admitted-per-role` so a reject-only pool fails before consuming founder review time.

**2026-09-06 free-encoder decision:** bot benchmarked the current BGE small v1.5 against two free,
local, 384-dimensional FastEmbed alternatives on the reviewed four-adapter ledger. Arctic Embed XS
improved raw AP (0.7194 → 0.7383) and local throughput, but complete v6 AP moved only 0.8980 →
0.8990 while backend/mobile/QA and three adapter holdouts slightly regressed. MiniLM was slower and
worse. Feed therefore keeps the existing BGE embedding contract; no job re-embedding or schema
change is authorized. Any later encoder change invalidates the current vector/calibration contract
and requires a full feed re-embed, new version stamps, OCI ARM resource verification, and a fresh
globally disjoint bot validation across ATS, Workday, niche, and JobSpy.

**2026-09-06 first post-v6 collection:** a warm-cache, delivery-disabled all-adapter run fetched
1,282 raw rows and wrote/embedded 94 with no malformed, scam, or embedding failures. Exact frozen
snapshot diffing reduced those writes to 58 titles absent before the run: ATS 1, JobSpy/Indeed 7,
and niche 50. Bot's global v5-normalized development exclusion reduced the scoring window to 55
jobs (ATS 1, JobSpy 7, niche 47). Workday ran successfully but its 197 titles were all known; an
additional four-board pass fetched 264 and also wrote zero. Therefore all four adapters were
operationally exercised, but this is not a four-family **new-title** validation window.

Niche supplied 83 writes in the source funnel (Cutshort, Internshala, Unstop); JobSpy supplied ten
writes from Indeed. LinkedIn and Naukri proxy attempts errored across all three configured proxies,
benching them and reducing the adaptive throttle from 1.0 to 0.25. Treat LinkedIn/Naukri coverage
as invalid for this run, not as zero job supply. Continue with later bounded rotations; do not
increase production cadence merely to force an evidence count.

`tools/diff_calibration_corpus.py` now freezes the pre/post hashes and emits only rows whose job ID
and NFKC/casefold/whitespace-normalized title were absent before the run. This prevents warm-source
duplicates from masquerading as fresh validation evidence. The exporter also supports explicit
process-local DNS/Atlas seed-list overrides and a bounded primary-selection timeout for evidence
workstations with unreliable SRV DNS; these options do not change system DNS or application
runtime configuration.

**2026-09-06 expanded collection checkpoint:** direct parser probes returned healthy pages from
all three niche sources (Unstop 30 rows, Cutshort 50, Internshala 50). A subsequent real niche
adapter tick completed 12/12 targets, fetched 234 rows across all three platforms, and wrote and
embedded 33 jobs with delivery disabled. This shows the preceding all-target failure was transient
transport weather, not a broken parser or invalid slug vocabulary. A larger follow-up contributed
more niche rows to the frozen snapshot diff.

A fresh-process ten-tick JobSpy run fetched 877 rows and wrote/embedded 337 with no scam,
malformed, or embedding failures. Indeed continued directly and supplied most of the new rows;
LinkedIn and Naukri also returned data through proxy 1. Runtime configuration still contains three
proxy endpoints, however: proxy 1 completed requests while proxy 2 and proxy 3 each accumulated
three transport errors and were benched for 300 seconds. Treat the latter two as unavailable from
this workstation despite any out-of-band “online” indication; do not interpret their failed
queries as zero market supply.

The exact diff from the prior frozen snapshot contains 299 new normalized titles: JobSpy 228 and
niche 71, sourced from Indeed 216, Unstop 28, Cutshort 26, Internshala 17, LinkedIn 9, and Naukri 3.
The post-run all-ages corpus contains 2,959 rows. Bot-side global development exclusion retained
289 of the 299 for scoring. This is broad and useful operational evidence, but it still has no new
ATS or Workday titles and therefore cannot close the literal four-family final-validation gate.
Do not increase cadence simply to manufacture that evidence; continue bounded rotations while
ATS and Workday contribute naturally.

### Q5 — shadow operation and handoff

- Continue collection with personalized delivery disabled.
- Hand the versioned corpus, provenance, query metrics, and known gaps to bot calibration.
- Re-run coverage whenever the ontology, query vocabulary, or embedding model changes.

**Exit:** bot thresholds are tested against the same heterogeneous supply that eventual delivery
will see.

## Decisions explicitly rejected

- restoring category classification or dropping non-tech jobs;
- all roles × all cities × all sites by default;
- using a discovery query as the job's role label;
- assuming ATS/Workday are complete because they are role-unfiltered;
- enabling newly widened delivery before semantic admission is safe;
- silently shipping vectorless jobs into rules-only personalization;
- defaulting unknown employment type to full-time.

### External validation supply checkpoint (2026-09-06)

Live collection remains the only evidence that can approve all four adapter families. It did not,
however, contain enough globally unseen backend admissions for the next frozen matcher test. Bot
therefore added a second, offline-only source: the MIT-licensed
`MichaelYitzchak/LinkedInJobPostings` historical snapshot. Its published 125 MB CSV hash was
verified, then 30,000 records were stripped to 21,069 unique title-only embeddings. This source is
not a feed adapter, is never written to the jobs collection, and contributes no query, role-family,
freshness, or publisher label to production logic.

The external snapshot exists only to stress recommendation membership and complete a statistically
possible blind boundary window. Passing it cannot close Q5 or prove LinkedIn/India coverage. Q5
still requires naturally new, globally disjoint ATS, Workday, niche, and JobSpy titles collected
through the delivery-disabled comparator.

### Downstream matcher result from widened and external supply (2026-09-06)

The widened live-adapter v6 review and the independent LinkedIn v7 review both rejected their
frozen admission candidates. This is a matcher result, not a reason to add more residual queries:
the failure analysis found unsafe learned lexical fragments (`back` and `full`) while raw BGE
cosine continued to rank the external titles strongly. Feed retrieval provenance successfully made
the source shift visible.

Query widening remains unchanged. Continue the broad-backbone plus measured residual-query design,
preserve `adapter_family`, `source`, `retrieval_target_id`, and `retrieval_query`, and keep delivery
disabled during collection. The bot must reconcile its role policy and replace the lexical
membership layer before a new live four-adapter window can serve as final evidence. Do not change
or multiply queries merely to compensate for a failed matcher.

### Later four-adapter validation window (2026-09-07)

The production-path development harness ran ATS, Workday, JobSpy, and niche with delivery disabled
and durable seen caches preserved. It fetched 2,787 raw rows, cleaned 2,771, deduplicated/repost-
recognized 2,562, and wrote/embedded 209 genuinely new jobs. Contributions were Workday 30,
JobSpy 73, and niche 106; ATS fetched 2,242 across eight active platform kinds but correctly wrote
zero because every row was already known.

JobSpy exercised Indeed, LinkedIn, and Naukri. One configured proxy stayed healthy; two encountered
transport errors and were automatically benched for five minutes. The throttle reduced itself from
1.0 to 0.25, no site reported a block, and the run still wrote 73 jobs. This supports the bounded,
paced residual-query design; it does not justify multiplying queries or treating proxy count as
guaranteed capacity.

The resulting offline export contains all four required adapter families and 5,334 deduplicated,
locally re-embedded test jobs. Bot-side global exclusion found 1,236 jobs whose IDs and normalized
titles had never appeared in development labels. This is sufficient for the frozen backend/full-
stack precision window, but ATS contributed no same-day novel jobs; freshness/source claims must
retain that caveat.

### V9 downstream validation supply (2026-09-07)

Human review rejected bot V8's semantic admission path; feed coverage and query widening were not
the cause. Bot V9 now combines complete-phrase evidence, all-role competition, explicit compatible
role neighbourhoods, and fixed absolute floors. On the saved four-adapter corpus it admitted only
29 backend and 57 broad-software pairs from 1,236 globally unseen jobs. This is useful live-shape
evidence, but 29 backend admissions cannot achieve a 90% lower Wilson precision bound even if all
are relevant.

The already-downloaded MIT-licensed LinkedIn title snapshot was therefore reused offline. The same
local BGE model embedded 20,801 unique bare titles, verified target scores against the prior frozen
cosine artifact, and produced 158 backend plus 542 broad-software V9 admissions. A 120-row blind
queue (60 per role) was selected with zero job/title overlap against all bot development labels.
This does not change feed queries, cadence, adapters, jobs, or delivery. Passing it is external
matcher stress evidence only; final live readiness still requires naturally novel ATS, Workday,
niche, and JobSpy evidence from the delivery-disabled comparator.
