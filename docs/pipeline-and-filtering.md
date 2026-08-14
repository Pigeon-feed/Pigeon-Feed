# Pipeline & filtering

The ingest pipeline ([`src/pipeline/pipeline.py`](../src/pipeline/pipeline.py)) is the
**single writer** of the `jobs` collection. It consumes `[RawJob]` from any structured adapter
and runs a uniform gauntlet, then hands off to the delivery worker via `jobs.status`. It never
pushes to the bot.

> **Two ingestion paths of different rigor.** Structured adapters (ATS/Workday/JobSpy/…) go
> through `pipeline.ingest()` — the full gauntlet below. The **RSS path does NOT**: the RSS
> discoverer writes `status="pending"` jobs straight to Mongo via `db.add_jobs`, and the
> enrichment worker later fills them in (Jina + Groq + embed) and flips them to `processed`
> without ever calling `pipeline.ingest()`. See [architecture](./architecture.md#the-rss--enrichment-path).

---

## The gauntlet (`ingest`)

For each `RawJob`, in order:

1. **Skip empties / within-batch URL dupes.** No URL or no title → skipped; a URL already
   seen this batch → skipped.
2. **Classify** (`categorize.classify_category`). Returns one of 8 tech categories, or `None`
   to **drop as non-tech** (counted `dropped.nontech`). See [Categorization](#categorization).
3. **Scam reject** (`ghost.hard_reject`). The **only hard drop** — outright scams (fees /
   deposits / WhatsApp-only / MLM / "selected without interview" / paid "typing" jobs). Counted
   `dropped.scam`.
4. **Quality tier** (`quality.quality_tier`). A source-trust *label* only: `verified_ats` (came
   straight from a company ATS) or `likely_real` (everything else). Not a filter — nothing is
   dropped here.
5. **Build `JobSchema`** (`to_schema`). Normalizes location/experience, sets `status`
   (`pending` if the source needs enrichment, else `processed`), `expireAt` (now + 10 days),
   `delivered` (`True` when the source is ingest-only, so the delivery worker skips it), and
   `dedup_key`.
6. **Gap-aware ledger dedup** (`db.dedup_and_ledger`). Collapses cross-posts and drops
   continuous reposts. See [Dedup](#dedup--the-gap-aware-ledger).
7. **Bulk write** the survivors (`db.add_jobs`, `$setOnInsert` upsert by `_id`).

It returns and logs a canonical `pipeline_ingest_complete` event: `fetched`, `candidates`,
`deduped`, `written`, `reposts`, `dropped_nontech`, `dropped_scam`, `per_category`,
`per_experience`.

### The filtering philosophy

- **Corpus = recall-maximal; delivery = precision-maximal.** The pipeline keeps almost
  everything tech (a vague or unknown role is *kept and ranked later*, not rejected). The only
  thing thrown away at write time is a scam. Precision — which jobs a given user actually sees —
  is the bot's job (per-user category/quality/volume matching).
- **Scam is the only hard drop.** The 12-signal ghost filter and the
  `verified/likely/low/ghost` scheme were **deleted** as brittle (see
  [decisions-log](./decisions-log.md)). Repost/age-laundering moved to the `seen_jobs` ledger;
  source-trust is the `quality_tier` label; the per-user quality bar is the bot's `source_bar`.

---

## Categorization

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

**Word-bounded regex, never substring.** Category keywords are normalized and boundary-matched
so short/ambiguous tokens don't false-match — e.g. ` .net ` won't match "cabinet"/"magnet",
` qa ` won't match "aqua", `intern` won't match "internal"/"international". This is the same
guardrail as `is_india`'s airport-code fix (see [sources-and-adapters](./sources-and-adapters.md)).

This module also owns `is_india` (the location gate applied by the global adapters, documented
in [sources-and-adapters](./sources-and-adapters.md)), `guess_experience`, and `_is_blocked`
(a recruiter/staffing-shell name blocklist used by the registry probes).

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
- `normalize_experience`: cleans free-form experience into a canonical band, falling back to a
  title-based guess.
- `experience_band`: buckets into a **bounded** enum (entry/junior/mid/senior/unknown) — this is
  what feeds metric labels and per-experience log counts (cardinality law).

Experience is also extracted from JD text by
[`src/pipeline/experience.py`](../src/pipeline/experience.py) (`extract_experience_from_jd`),
which the ATS/Workday fetchers call on the JD HTML their APIs return (regex only, no LLM;
strips HTML, sanity-bounds years).

---

## Dedup — the gap-aware ledger

`dedup_key(title, company, location)` ([`ghost.py`](../src/pipeline/ghost.py)) normalizes away
city/seniority/req-id/years so the same role cross-posted across boards maps to one key —
**but keys on location too**, so the same role in different cities stays separately deliverable.

`db.dedup_and_ledger(schemas)` ([`db.py`](../src/database/db.py)) then:

1. **Within-batch collapse** by key, preferring an **ATS-sourced** member on a collision (so an
   Indeed repost of a Lever job doesn't win over the direct ATS posting).
2. Look up each surviving key in the `seen_jobs` ledger.
3. A key **last seen within `LEDGER_GAP_DAYS`** (default 21) → **drop** as a continuous repost
   we already delivered. A key unseen, or last seen **after a longer gap** → **survivor**
   (new, or a new hiring cycle → treated as fresh, *not* demoted).
4. Record `{last_seen, first_seen, repost_count}` for every key seen this run (best-effort).

The ledger has its own TTL (`SEEN_TTL_DAYS`, default 60) so a key not seen for that long is
forgotten and its next appearance counts as new. See [data-model](./data-model.md).

---

## Embedding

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
- **India gate at the adapter, not the pipeline.** Applying it globally in the pipeline would
  wrongly drop India-native "Remote" postings. Only the *global* boards (ATS/Workday) need the
  gate, and they apply it at fetch. This is a deliberate seam.
- **Word-bounded regex everywhere.** The `.net`/`intern`/airport-code bug family (substring
  matches producing false positives) is guarded by boundary-anchored patterns and normalized
  keyword matching. An agent must not "simplify" these into substring checks.
- **`dedup_key` includes location.** A multi-location role is genuinely multiple opportunities;
  collapsing them would hide jobs. Cross-posts of the *same* (company, role, location) still
  collapse.
