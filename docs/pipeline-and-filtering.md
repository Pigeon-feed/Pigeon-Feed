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

[`src/pipeline/embed.py`](../src/pipeline/embed.py) is decoupled from ingest. A scheduled sweep
(`embed_pending_jobs`, every 3 min) drains `embedding_status="pending"` jobs, computes a
384-dim MiniLM vector locally (fastembed ONNX int8), and stores it as BSON BinData. It is
**best-effort and never raises** — an embedding failure leaves the job `pending` to retry and
never blocks the write that already happened.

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
