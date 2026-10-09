# Pipeline & filtering

> **Current-state correction (2026-09-05):** the job-category classifier and the non-tech
> category drop were deleted on 2026-09-04. The current corpus is multi-domain. The long
> categorization material later on this page is retained only as a historical failure analysis;
> it is not the active pipeline or the planned matching design.

The ingest pipeline ([`src/pipeline/pipeline.py`](../src/pipeline/pipeline.py)) is the
**single writer** of the `jobs` collection. It consumes `[RawJob]` from any structured adapter
and runs a uniform gauntlet, then hands off to the delivery worker via `jobs.status`. It never
pushes to the bot.

The active location, publication-time, source-identity, revision, and cheap-gate contracts are
documented in [job truth contracts](job-truth-contracts.md). Those contracts supersede the older
URL/company-title assumptions retained in historical sections below.

> **Two ingestion paths of different rigor.** Structured adapters (ATS/Workday/JobSpy/…) go
> through `pipeline.ingest()` — the full gauntlet below. The **RSS path does NOT**: the RSS
> discoverer writes `status="pending"` jobs straight to Mongo via `db.add_jobs`, and the
> enrichment worker later fills them in (Jina + Groq structured fields) and flips them to `processed`
> without ever calling `pipeline.ingest()`. See [architecture](./architecture.md#the-rss--enrichment-path).

---

## The gauntlet (`ingest`)

For each `RawJob`, in order:

1. **Build cheap truth facts.** Validate title/URL, derive `job-location/v1`, source-specific
   freshness, exact source-listing identity, and a summary fingerprint.
2. **Bulk novelty/applicability decision.** One source-listing read identifies terminal location,
   date, identity, unchanged-poll, and evidence-backed repeat-campaign outcomes before expensive
   normalization.
3. **Scam reject** (`ghost.hard_reject`). The **only content hard drop** — outright scams (fees /
   deposits / WhatsApp-only / MLM / "selected without interview" / paid "typing" jobs). Counted
   `dropped.scam`.
4. **Quality tier** (`quality.quality_tier`). A source-trust *label* only: `verified_ats` (came
   straight from a company ATS) or `likely_real` (everything else). Not a filter — nothing is
   dropped here.
5. **Build `JobSchema`** (`to_schema`). Normalizes experience and job type, extracts bounded role
   evidence, and writes the already-resolved identity/location/freshness facts. It sets `status`
   (`pending` if the source needs enrichment, else `processed`), `expireAt` (now + 10 days),
   `delivered` (`True` when the source is ingest-only, so the delivery worker skips it), and
   `dedup_key`.
6. **Exact identity/campaign handling.** Stable listing edits update one document; only
   evidence-backed campaigns share a delivery identity. Company + title never deletes a job.
7. **Disposition-aware write** (`db.add_jobs`). New durable rows, stored revisions, and same-ID
   returns after the 45-day absence are distinct outcomes. A revision preserves delivery state and
   cannot enter immediate delivery. A return uses one persistent, retryable episode transition.
8. **Durable handoff.** Only genuinely inserted or newly elected episode rows that are still fresh
   and applicable to the source are submitted to the non-blocking pusher. One bounded Mongo read
   enforces that every handed-off ID still exists; the sweep remains the recovery authority.

It returns and logs a canonical `pipeline_ingest_complete` event including `fetched`,
`candidates`, `deduped`, `written`, `reposts`, `dropped_scam`, embedding counts, and
`per_experience`. Category and embedding counters belong only to historical logs.

### The filtering philosophy

- **Corpus = recall-maximal; delivery = precision-maximal.** The pipeline keeps legitimate jobs
  from every domain. A vague or unknown role is kept for later evaluation, not silently forced
  into a category. Role relevance and user applicability are the bot's job.
- **Precision is not a quota.** The bot may reject an irrelevant or inapplicable job, but once a
  job passes those gates it must be delivered. There is no daily cap, top-K, percentile quota,
  or diminishing bar.
- **Scam is the only hard drop.** The 12-signal ghost filter and the
  `verified/likely/low/ghost` scheme were **deleted** as brittle (see
  [decisions-log](./decisions-log.md)). Repost/age-laundering moved to the `seen_jobs` ledger;
  source-trust is the `quality_tier` label; the per-user quality bar is the bot's `source_bar`.

---

## Historical categorization — deleted 2026-09-04

> Everything in this section records the old technology-only classifier, its production audit,
> and why it was removed. Do not use these category rules for ingestion, matching, query design,
> or evaluation. The accepted replacement is described in
> [multi-domain source expansion](archive/multi-domain-source-expansion-plan.md) and the bot's
> [personalization implementation plan](https://github.com/Pigeon-feed/pigeon-bot-service/blob/main/docs/archive/personalization-implementation-plan.md).

[`src/pipeline/categorize.py`](../src/pipeline/categorize.py). `classify_category(title, extra,
source_scoped)` is **fail-safe toward keeping tech**, in strict order:

1. A **specific tech bucket** wins (checked first, so "Security Engineer" → cybersecurity, not
   generic software). The 8 buckets: cybersecurity, data science & AI, cloud/DevOps/infra, QA &
   testing, UI/UX & product design, product & project management, IT support & admin, software
   engineering & development.
2. A **clearly non-tech** title drops (`NON_TECH_RE`: sales, HR, finance, civil/mechanical
   engineer, "sales engineer", customer success, …) → returns `None`.
3. **Any tech signal** (`BROAD_TECH_RE`) — *or* a `source_scoped` source (one already scoped to
   tech, e.g. JobSpy's tech search, Unstop's IT category) — keeps the job, defaulting to
   software engineering. This is what lets emerging/unknown roles survive.
4. The **truly ambiguous tail** falls to an optional Groq LLM classifier (`CATEGORY_LLM`, off by
   default; cached), else `None`.

### Step 4 is ROUTED, not dumped

A job kept at step 4 used to be filed under software engineering, always. Measured 2026-08-27,
**10,553 of the 23,338 jobs in that bucket (45%) were there by default**, and the token that
saved them frequently named a domain of its own — `azure` 150, `snowflake` 45, `cyber` 75,
`testing` 87, `informatica` 56, `sailpoint` 26. Software became the dumping ground, the other
seven buckets were starved, and a user who subscribed to data or security never saw the job.

`_route_default` reads the signal instead of discarding it, in a fixed order — **cyber → QA →
data → cloud**, narrowest first, because "Cloud Security Engineer" is a security job and "Azure
Data Engineer" is a data job. Two guards keep it honest:

- **`_STACK_RE`** — a language, framework or enterprise platform names the *craft*, not the
  domain, so it blocks the cloud route. "Java AWS Developer" is a Java job that runs on AWS;
  69 live titles of that shape were being filed under cloud on the provider name alone.
- **`ai` / `agentic` are a separate, last tier.** They are the buzzwords of the moment and get
  bolted onto titles whose real domain is something else, so they only name the domain when
  nothing else in the title does. "AI Architect" is an AI job; "Senior ServiceNow Developer -
  Agentic AI" is not.

**QA is read before the technology-heavy buckets.** A testing *role* word says what the person
does; a technology name only says what they do it with. With data-science read first, "Gen AI
Test Engineer", "Data QA - Snowflake" and "Software Test Engineer (ETL tester)" all landed
outside QA — 61 titles, every one a tester.

Result on the same 39,242 live titles: the software bucket falls from **59.1% to 51.4%** of kept
jobs; data science +1,464, cloud +633, cybersecurity +411, QA +59.

**Word-bounded regex, never substring.** Category keywords are normalized and boundary-matched
so short/ambiguous tokens don't false-match — e.g. ` .net ` won't match "cabinet"/"magnet",
` qa ` won't match "aqua", `intern` won't match "internal"/"international". This is the same
guardrail as `is_india`'s airport-code fix (see [sources-and-adapters](./sources-and-adapters.md)).

A **short single-token keyword** (≤5 chars, no explicit boundary space of its own) is compiled
to `\bkw(?![a-z])` rather than tested with `in`. Longer and multi-word keywords stay substring
tests, which is what lets a stem find its inflections (`cryptograph` → "Cryptography",
`product design` → "Product Designer"). See [the production audit](#the-2026-08-27-production-audit)
for the six abbreviations this was hiding.

### Two rules that decide who out-ranks whom

The order above (bucket **before** veto) is right for a keyword that names software and wrong
for one that names only a role. Two refinements carry that distinction:

- **`WEAK_BUCKET_KEYWORDS`.** A bucket keyword that names a generic *role* — `project manager`,
  `application engineer`, `quality engineer`, `analytics`, `infrastructure`, ` qa ` — loses to a
  non-tech domain word in the same title, or in the source's own `extra`. A keyword that names
  software or a software platform (`sap`, `data scientist`, `embedded`, `wordpress developer`)
  still wins, which is what keeps "Package Consultant-SAP HR" and "Lead Data Scientist-
  Marketing". A title that also names a real technology (`TECH_NAME_RE`) is exempt from the
  weak rule, which is what keeps "Tech Lead - Data Warehouse" and "Salesforce Marketing Cloud
  Technical Lead".
- **`_specific_tech_signal`.** "Does this title carry a tech signal of its own?" is asked in two
  places (the prose veto at step 2p, and the weak rule above). It strips generic *role* words
  first — `engineer`, `developer`, `technical`, `analyst`, `manager`, `lead`, `senior`,
  `trainee`, … — because the bare word "engineer" is not a domain signal. Without this,
  "Graduate Engineer Trainee", "Quality Control Engineer" and "Planning Engineer" were shielded
  from their own descriptions saying *mechanical*, *production*, *manufacturing*.

`TECH_NAME_RE` is the other half of `BROAD_TECH_RE`: strings that only ever appear because
someone meant the technology (java, kubernetes, S/4HANA, ServiceNow, VLSI, …). It deliberately
excludes every tech-flavoured English word — `it`, `platform`, `security`, `cloud`, `technical`,
`architect`, `automation`, `analytics`, `testing` — and it deliberately excludes BIM, CAD and
PLM, which are construction and mechanical technologies.

This module also owns `is_india` (the location gate applied by the global adapters, documented
in [sources-and-adapters](./sources-and-adapters.md)), `guess_experience`, and `_is_blocked`
(a recruiter/staffing-shell name blocklist used by the registry probes).

### The 2026-08-27 production audit

Two weeks after full deployment the founder reported mechanical, HR and sales jobs arriving in
the feed. The whole of `content_pipeline.jobs` and `delivery_events` was read with read-only
scripts (**39,242 jobs** over 2026-08-16..26, **49,462 pushes** to 7 users) and every stored
title was replayed through the classifier to find which branch had kept it.

**What was found.** Measured against an independent, deliberately conservative lexicon of
non-software job families, **1,590 stored jobs (4.1%)** were clearly not software, and
**1,969 of the 49,462 pushes (4.0%)** carried one of those titles. Four separate causes:

| # | Cause | Scale |
|---|---|---|
| 1 | `BROAD_TECH_RE` keeps a job on the bare word `engineer` | 3,446 jobs kept on that one word; `developer` 1,044, `technical` 653, `\|`ai`\|` 903, `\bit\b` 342 |
| 2 | A generic-role bucket keyword out-ranks the non-tech veto | 690 jobs whose title ALSO matched `NON_TECH_RE` |
| 3 | `NON_TECH_RE` had no pattern for whole job families | 1,474 noisy titles nothing even tried to veto |
| 4 | Step 4 reads `BROAD_TECH_RE` over 400 chars of description PROSE | 3,573 jobs (9.1%) whose title says nothing technical at all |

Cause 4 is the largest and the most surprising: `BROAD_TECH_RE` contains `\bit\b`, so **the
English pronoun "it" is a tech signal**. Every one of five hand-written non-tech job
descriptions (BPO, graphic design, insurance sales, school teacher, civil site engineer) is
kept by that token alone. Two thirds of the 3,573 are titled "Manager", "Analyst", "Intern",
"Graphic Designer", "MIS Executive"; 3,340 of them were delivered.

Two ambiguous words in `BROAD_TECH_RE` were doing the same thing on titles: `\bagent\b` kept
"Telesales Agent", "Patent Agent" and "Cargo Operations Agent"; `\bmodel\b` kept "Central Model
School" and "FRTB Model Validation - Market Risk". Both were there for AI work, which is now
named explicitly.

**Independent confirmation.** The bot records its own job-vs-user cosine for every push, from a
different system and from the job text rather than the title. It agrees with the branch
attribution — mean `sem` 0.835 for a bucket-matched job, 0.822 for a broad-signal job, 0.809 for
a prose-only job — and so does the only real user feedback in the data: apply-click rate 0.214%,
0.164%, **0.042%**.

**What shipped.** Causes 1–3 are fixed in the rules and measured on the same 39,242 titles:
**869 jobs (2.21%) newly dropped, 84% of them confirmed non-software** by the independent
lexicon; 28 re-bucketed; 28 newly kept; hand-reviewed false drops ≈ 10 titles. Replayed over
the real deliveries that is **1,019 fewer pushes** and **45% of the visible noise** removed.
At that historical point all 2,290 tests passed and the production cases were pinned in a
category audit test. That test was removed with the classifier on 2026-09-04.

Cause 4 ships **behind `CATEGORY_PROSE_STRICT`, default OFF**, because it cannot be measured
offline: `extra` is only the first 400 characters of the description, which is often company
boilerplate, so requiring a technology name there might drop real jobs. While it is off the
pipeline shadow-counts it — `prose_only_keeps` and `prose_only_no_tech_name` in
`pipeline_ingest_complete` — so the switch can be flipped on observed numbers. `prose_only_keeps`
is "rows kept by their description alone"; the second is the subset the switch would drop.

**Judgment calls made, each one token wide.** `presales` is vetoed (a presales engineer is
technical, but the job is selling); so are `school`, `facult(y|ies)` and `\brecruit\w*` (training
and hiring roles, not building roles). Deleting the token brings the family back.

**Known residual, accepted.** `sap` and `erp` are strong keywords, so "ERP Sales Consultant" and
"SAP Program Admission Counselor" still get through — the same rule keeps ~60 real SAP jobs, and
that trade is worth it. A bare "Graduate Engineer Trainee" from a source with no `extra` still
defaults to software; with `extra` the prose veto now catches it.

### The India gate is NOT in the pipeline

`pipeline.ingest()` deliberately does **not** call `is_india`. The India filter is applied
**job-level inside the global adapters** (ATS, Workday) at fetch time. India-native sources
(Naukri, Niche, Wellfound, JobSpy-India) must *not* be re-filtered, because for them "Remote"
means India-remote — dropping it would discard real India jobs. (The function itself lives in
`categorize.py` for reuse, but the pipeline never invokes it.)

---

## Normalization

[`src/pipeline/normalize.py`](../src/pipeline/normalize.py) gives every source a clean, uniform
display value (structured sources carry raw fields; only RSS jobs are LLM-cleaned):

- `normalize_location`: known Indian city > `Remote` > `Hybrid` > cleaned raw > `India`.
  Canonicalizes variants (Bengaluru→Bangalore, Gurugram→Gurgaon, …).

  **A locality is folded to its metro; a separate city is not** (2026-08-27). "Nanakramguda"
  *is* Hyderabad and "Whitefield" *is* Bangalore, so naming the metro is truthful and it is the
  only form a reader or the bot's location map can match. Ahmedabad, Kochi, Coimbatore and
  Jaipur are **not** suburbs of anything — folding them onto a metro would be a lie, and the
  honest fix for them is an onboarding option. The state suffix is dropped once the city is
  known: "Madurai, Tamil Nadu" → "Madurai", because the bot's `tamil nadu → chennai` fallback
  was otherwise matching a Madurai job to a Chennai user 500 km away. A location that names
  *only* a state stays a state, which is what that fallback is for.

  Measured: 13.4% of stored jobs (5,273; 4,674 delivered) sit in a location that matches none of
  the nine onboarding options and therefore score the same 0.4 default for every user. The
  biggest blocks are 'India' (1,289), Ahmedabad (~1,000 with its Gujarat cluster), Kerala (473),
  the Chandigarh/Mohali tricity (365) and Coimbatore (263) — all bot-side onboarding decisions,
  not feed bugs. See [known-issues](./archive/known-issues.md).
- `normalize_experience`: cleans free-form experience into a canonical band, falling back to a
  title-based guess.
- `experience_band`: buckets into a **bounded** enum (entry/junior/mid/senior/unknown) — this is
  what feeds metric labels and per-experience log counts (cardinality law).

Experience is also extracted from JD text by
[`src/pipeline/experience.py`](../src/pipeline/experience.py) (`extract_experience_from_jd`),
which the ATS/Workday fetchers call on the JD HTML their APIs return (regex only, no LLM;
strips HTML, sanity-bounds years).

### Experience must be GROUNDED (2026-08-27)

The bot turns these strings into a hard `(min, max)` filter — `Senior-level` becomes 5–100
years, `Entry-level` becomes 0–1 — so a wrong value does not merely mislead, it excludes.
The audit re-fetched **1,356 live job descriptions** and compared them with what the feed had
stored. Three things were wrong, in order of size:

**1. The title guess suppressed the request that would have grounded it.** LinkedIn's
`needs_detail` skipped the description whenever `guess_experience(title)` returned anything, so
"Senior Backend Engineer" and "Junior Software Engineer" never had their JD read at all. Of 72
such live jobs re-fetched, **the guess agreed with the description 0 times**. The JD stated a
real figure on 26 of the 36 senior ones and it ranged from *2+ years* to *10+ years* — "Senior
Software Engineer" asking 3+, "Cloud Engineer, Senior Associate" asking 2–4 — against the 5–100
the feed was asserting. Now only an explicit **number** in the title is decisive (1.8% of rows);
everything else is worth the request. Cost: the detail population goes 67% → 98%, about **+351
requests/day** against a per-IP wall measured at ~1,200/hour, and `_enrich` spends the budget
worst-first so the rows that lose out are the ones a guess can at least approximate.

**2. A board's seniority LABEL beat the description.** `smartrecruiters_exp` read the label
first. SmartRecruiters posts many senior roles under "Associate" → `Entry-level` → 0–1 years:
**24 of 161 re-checked jobs** were stored Entry-level while their own JD asked 4–12 years
("Staff Data Engineer", JD "minimum of 6+ years"). Every one was offered to freshers as a
perfect match. The JD is now read first; the label is the fallback.

**3. The extractor took the first figure it could parse, and a company's age is written before
its requirements are.** 203 of the re-fetched JDs state two or more different figures, and the
first-match rule landed above the document's lowest requirement 178 times — "Intern Engineer
Software Testing" at 25+ years, "Trainee Content Engineer" at 30+. `extract_experience_from_jd`
now **ranks** candidates: drop company boilerplate (a subject test — a possessive, a headcount,
a first-person clause — not a noun list, which threw away "technical leadership role"), prefer a
sentence with a requirement cue, apply a 20-year plausibility ceiling *only when something lower
exists*, then take the first survivor in document order.

**The shapes a requirement is written in (re-checked 2026-08-27, second pass).** The founder's
follow-up was the right one: not every company writes it the same way, and a format we do not
match reads as "not stated", which sends the job to everyone. A survey of **1,329 full job
descriptions** found nine shapes with no pattern at all. `_EXP_RE` is now one regex per shape
instead of one alternation addressed by group index, and it gained:

| shape | example | why it was missed |
|---|---|---|
| the LABEL form | `Experience: 5 Years`, `Exp - 3-5 yrs`, `YoE: 4` | `experience\s+(?:of\s+)?` could not cross a colon |
| MONTHS | `6+ months of experience`, `12 to 18 months` | no month unit at all — 75 occurrences, and the natural unit for internships |
| decimals | `2-2.9 yrs`, `4.5-6.5yrs`, `4.5 years` | `\d{1,2}` has no decimal |
| word numbers | `two years`, `Four plus years`, `six months` | digits only |
| missing qualifiers | `minimum of 6 years`, `atleast 3`, `more than 3`, `not less than 4` | not in `_QUAL` |
| trailing qualifier | `5 years and above`, `4 years or more` | only `(Required)` was handled |
| `N <unit> [of] experience` | `6+ years of product management experience`, `10-year experience` | the commonest phrasing in English, and it had no shape |
| unit on both ends | `0Yrs - 1Yrs`, `3 yrs to 5 yrs` | the range wanted one unit at the end |
| `N-M+ years` | `6-10+ years` | the trailing plus broke the range, so it read as `10+ years` — four years high |

Two guards came with them, because widening a matcher widens its false positives:

- **A bare shape needs its sentence to say what it is about.** `3-6 month go-live period`,
  `hold up without rework within 12 to 18 months` and `where our scale is headed in the next 1-2
  years` are all durations, not requirements. A shape carrying its own qualifier is evidence on
  its own; a bare one is discarded when it reads as a duration and no requirement cue is nearby.
  Months are always treated this way; a bare *year* range only needs the cue when a duration
  word is standing next to it, which keeps `3 - 5 years` on its own line working.
- **`strip_html` now triggers on `&` as well as `<`.** 824 of the 1,329 descriptions (62%) are
  HTML-**escaped** and contain no raw `<` at all — Greenhouse stores `&lt;p&gt;` — so the entity
  decoding this module exists for was being skipped on the documents that actually needed it,
  and a label stayed separated from its figure by `&lt;/strong&gt;`.

Measured over the same 1,329 descriptions: coverage **63.0% → 66.7%**, 53 requirements newly
found, 50 minimums corrected downward, 4 lost (three of them a company's age: 30+, 30+, 26+).

**Canonical provenance is now recorded.** `experience_contract.py` writes the untouched bounded
claim, exact fractional-year minimum/maximum, required/preferred semantics, zero/conflict/hard-max
flags, and one of `jd_numeric` · `structured_numeric` · `board_label` · `derived_context` ·
`title` · `unknown`. Missing provenance is `unknown`, never an assumed JD claim. A `title` value
is a placeholder, not an answer — it also marks the row
`detail_status="pending"` so the repair sweep revisits it, which it never did before (the old
condition required an *empty* experience, so a title guess counted as settled).

The bot receives these fields unchanged. Only `jd_numeric` and `structured_numeric` may hard-gate
as employer numbers or appear on the card. Board labels and internship/fresher context remain
separate evidence classes and cannot silently turn into numeric years.

---

## Dedup — the gap-aware ledger

`dedup_key(title, company, location)` is retained as a legacy/shadow candidate key only. Active
identity comes from the native source listing, optional authoritative employer opening, and the
high-precision campaign contract in [`identity.py`](../src/pipeline/identity.py).

`db.dedup_and_ledger(schemas)` ([`db.py`](../src/database/db.py)) then:

1. **Within-batch collapse** by exact source listing (legacy documents may still use the fuzzy key).
2. Look up each surviving key's delivery clock on its listing-memory row (the former `seen_jobs`
   collection, merged into the SQLite listing memory on 2026-09-30).
3. A delivery-eligible key **last seen within `LEDGER_GAP_DAYS`** (default 45) → suppress the
   same activity cycle;
   we already delivered. A key unseen, or last seen **after a longer gap** → **survivor**
   (new, or a new hiring cycle → treated as fresh, *not* demoted).
4. After the job write succeeds, advance the delivery clock for rows that were delivery-eligible
   (best-effort).

The clock lives on the listing row, which a stored listing keeps for `SOURCE_LISTING_TTL_DAYS`
(60) after it was last seen, so a key not seen for that long is
forgotten and its next appearance counts as new. See [data-model](./data-model.md).

---

## Historical local embedding design (retired 2026-09-10)

Everything in this section through the retry-sweep discussion is retained only as the measurement
record for the removed BGE path. `src/pipeline/embed.py`, fastembed/ONNX dependencies, model
preload/cache, vector schema fields, and inline calls no longer exist. The active pipeline is the
seven-stage gauntlet above and the bot owns hosted semantic inference.

Jobs are embedded **inline, on the ingest path, before the Mongo write**
([`embed_schemas_inline`](../src/pipeline/embed.py)). `pipeline.ingest` runs it between the
ledger dedup and `add_jobs`, so a row reaches Mongo already carrying its 384-dim `bge-small`
vector as BSON BinData.

**There is no sweep.** `embed_pending_jobs` was deleted on 2026-08-10. Inline is the only path.

### Why it moved (2026-08-09)

It used to be the reverse: the row was written `embedding_status="pending"` and a 3-minute sweep
gave it a vector afterwards. Two problems.

**Nothing ordered the sweep before delivery.** The delivery query never checked for a vector, so
a job written at minute 0 and delivered at minute 5 could reach the bot with none — and the bot
does not fail on a missing vector, it silently drops the semantic signal (40% of the match score)
and renormalizes the other two. Inline embedding makes the ordering structural instead of a race.

**The wait was never justified by the work.** Measured on one verified core: **48.6 jobs/s**. The
largest burst ever recorded on either cluster (901 rows written in one minute, prod, 2026-08-02)
embeds in about **19 seconds** idle, or **56 seconds** while a source tick is also running,
against a 3-minute tick. Typical is p50 = 2 rows.

### Batch size 1, one ONNX thread

Both measured, on one core, 5 interleaved repetitions, min of each:

| batch | jobs/s | peak RSS |
|---|---|---|
| **1** | **48.6** | 256 MB |
| 2 | 48.0 | 255 MB |
| 4 | 45.5 | 256 MB |
| 8 | 41.6 | 256 MB |
| 16 (previous) | 36.9 | 276 MB |
| 32 | 32.1 | 330 MB |
| 64 | 27.1 | 435 MB |

Monotonic on both axes, so there is no trade-off here: on one core a bigger batch is **slower and
heavier**. Batching pays off when there are parallel compute units to fill; with one thread there
are none, and every sequence in a batch is padded to the longest in it (job texts run 84–263
chars). ORT's arena never returns pages, so the largest batch ever seen becomes permanent
resident memory.

`batch_size` is passed explicitly because fastembed's own default is 256 — the slowest and
heaviest setting measured.

**No lock.** Concurrent embedding was measured against serialised (3 threads x 300 jobs, one
core): 18.6 s / 255 MB vs 18.7 s / 255 MB — identical, so a mutex would only have made waiters
hold a shared blocking-pool worker. ONNX releases the GIL, so a source tick running during a
901-job burst keeps **67% of its solo CPU throughput** with no stall over **40 ms**; the embed
absorbs the contention, nothing else stalls.

### Why there is no retry sweep

The sweep survived one more day as a 15-minute retry, then went too, because it could not do the
job it appeared to do.

Follow what a repaired vector is worth. The bot reads the vector out of the shared `jobs`
collection at the moment it **scores** a job, and that happens once — when the feed pushes it.
`delivered` is then set and the job is never pushed again. A vector written after that push
therefore arrives after the only moment it could have changed anything: the user has already
received, or not received, that job. **The sweep repaired the data and never the outcome**, while
reading like a safety net.

What replaced it is making the failure not happen:

- **`preload()` at startup** — an unloadable model is the one embedding failure that hits every
  job at once, so it surfaces as one loud line at boot instead of a quiet failure inside whichever
  source ticked first, where it reads as "that source is broken".
- **`MAX_EMBED_CHARS` (2000)** — `job_summary` is source-controlled and unbounded. The ceiling is
  past bge-small's own 512-token context, so it discards only text the model would have discarded
  anyway, and it makes the cost of one row bounded.
- **One in-process retry** — ~20 ms, covers the transient case, needs none of the machinery.

### One row at a time, so one bad row costs one vector

`embed_schemas_inline` embeds **per job**, in a loop, exactly like every other stage of the
pipeline. Classify runs a per-row `try` that counts a malformed row and carries on; the write
uses `ordered=False` so one rejected document does not stop the rest. Embedding was the only
stage without that isolation — it handed the whole tick to the model in one call, so a raise on
row 500 of 901 discarded the 499 vectors already computed, the retry hit the same row again, and
**all 901 shipped with no vector**.

This costs nothing, because the model was already doing one text per forward pass
(`_EMBED_BATCH = 1`). The only thing ever shared across rows was the failure. Measured on one
verified core, 128 real job texts, 5 reps: one call over the list **46.9 jobs/s**, one call per
row **47.4 jobs/s** — per-row is marginally *faster*, i.e. identical. A 901-job burst is 19.2 s
either way.

Each row retries once (~20 ms) for a transient blip. The retry is per row, not around the batch:
around the batch it re-ran every good row to get back to the bad one.

**`_MAX_CONSECUTIVE_FAILURES` (3) stops the loop when the model itself is down.** Per-row
isolation is for a *poison row* — one job whose text breaks the tokenizer. Faced with a dead
model, the same loop would attempt every row twice (1,802 doomed calls for a 901-job tick) while
holding a blocking-pool worker, turning a quality problem into an availability one. A short run
of *consecutive* failures is what separates the two: a bad row is surrounded by good ones, a dead
model fails everything. A single success resets the counter, so a scattered handful of bad rows
never trips it. The alert says which case it was, because the responses differ — a poison row is
a data problem to look at later; a dead model means every job ships without a semantic signal
until someone intervenes.

### Failure is still safe, and now also loud

Two rules, pulling in opposite directions on purpose:

- **A failure must never delay or drop the job.** The row is written and pushed either way. A job
  scored on experience and location alone is worth far more than a job that never arrives.
- **A failure must never be quiet.** The row is marked `embedding_status="failed"` — not
  `pending`, because nothing is coming, and a status that promises a retry is how a silent hole
  gets read as a queue. `feed_embed_failures_total` increments and an admin alert fires.

The honest cost of having no sweep: such a row keeps no vector for its whole 10-day life, which
affects later corpus search and click-personalisation — not the delivery that already happened.
Observed rate: **0 rows on both clusters**.

### The RSS path has its own hook

RSS jobs do not go through `pipeline.ingest` (the discoverer calls `add_jobs` directly), so they
are embedded in `JobWorkerService._inline_embedding`, inside the same update that flips the row to
`processed`. It has to be at the flip and not at discovery: a freshly discovered RSS row has no
company, location or summary yet, so a vector built then would describe a nearly empty document
and be stale the moment extraction filled the fields in. (`RSS_ENABLED=0` today.)

---

## Design decisions & rationale

- **Single writer.** Only `pipeline.ingest` writes `jobs` (the RSS path writes `pending`
  placeholders the enrichment worker fills — still a single conceptual owner). Delivery is a
  separate worker that only reads + flips `delivered`. This keeps the write path auditable and
  the components decoupled through `jobs.status`.
- **Scam-only hard drop.** Ghost heuristics (age/evergreen/staffing/role-mismatch) were removed
  because they were unreliable and dropped real jobs. Scams are unambiguous, so they're the one
  thing we reject. Everything else survives to be ranked. Repost handling moved to the observed
  behavior of the `seen_jobs` ledger, which is data-driven rather than heuristic.
- **Recall corpus, precision delivery.** A vague role is *ranked, not rejected* — the feed's job
  is to have the job at all; the bot decides who sees it. Over-filtering here is unrecoverable
  (the job is gone); over-keeping is cheap (TTL + the bot's per-user gate).
- **One India verdict.** Adapters pass source evidence and may cheaply reject only an explicit
  `ineligible` result. `location_contract.py` owns the authoritative tri-state decision; unknown
  global rows remain non-deliverable rather than being guessed into India.
- **Word-bounded regex everywhere.** The `.net`/`intern`/airport-code bug family (substring
  matches producing false positives) is guarded by boundary-anchored patterns and normalized
  keyword matching. An agent must not "simplify" these into substring checks.
- **Location is evidence, not identity.** A single opening can have many cities and two separate
  requisitions can share one city. Native listing/requisition evidence owns identity.
