# Open-Vocabulary Role Matcher: Feed Runtime Boundary

Date: 2026-09-07

Status: frozen four-adapter release validation passed; compact-evidence contract implemented;
bot runtime shadow implemented but disabled by default

Validation update 2026-09-08: the unchanged job-neutral-card → Voyage 4 primary-occupation
candidate passed the combined time-forward V3 + Workday supplement. It reviewed 164 admissions,
161 true and three false (98.17% precision; 94.76% Wilson lower 95%), with every adapter family
above the predeclared 35-admission minimum. `threshold_refitted=false`. This approves downstream
shadow integration at the fixed `0.63802546` floor; it does not enable delivery enforcement or add
any feed-side role classifier, query widening, or volume limiter.

Implementation update 2026-09-08: the role-neutral evidence contract and lossless intake
acknowledgement are code-complete locally. ATS descriptions, Workday details, JobSpy descriptions,
and Niche description/work-function signals now reach the single-writer pipeline, which persists a
bounded excerpt, explicit state, source/extraction route, SHA-256 content hash, and extractor
version. No hosted vector, verifier, or admission behavior has been enabled by this phase.

The selected research candidate does not classify a job into the current 71 role IDs. The planned
feed responsibility is to normalize each unique title, request one `voyage-4` 512-dimensional
`document` embedding, and cache it under a versioned provider/model/input-type key. Existing BGE
vectors remain unchanged in their old namespace until migration is explicitly implemented.

The offline-fitted shared fusion may additionally preweight the selected Voyage vector:

```text
projected_job_vector = job_embedding * shared_512_dimension_weights
```

This is 512 multiplications once per job. It loads no local model or tokenizer and contains no
role/domain vocabulary. A new role is represented by a Voyage `query` role-card vector on the bot
side; feed does not need to know that the role exists.

The proposed ownership is:

- feed: one cached hosted title embedding, optional one shared preweighting step, version stamps;
- bot: role-card embeddings computed once, batched job/card dot products, shared lightweight
  verifier, global accept/abstain decision;
- offline laptop/dev: fit the projection/verifier and validate it;
- neither service: per-job assignment into an exhaustive role taxonomy.

No query/adaptor behavior changes. ATS, Workday, Niche, and JobSpy may introduce titles from any
domain; unsupported pairs abstain without deleting the job. The role matcher never caps delivery:
every job that passes relevance and the separate applicability gates remains eligible.

The complete research rationale and measurements live in the bot repository at
`docs/open-vocabulary-role-matcher-research-2026-09-07.md`.

## Selected title-only service shape

The follow-up bake-off measured BGE-small, JobBERT-v2, Voyage 4/Lite/Large, Gemini Embedding
001/2, and both OpenAI v3 embedding families. Voyage 4 with a fixed open role card and shared fusion
gave the strongest complete-ledger ranking. It avoids a local 200 MB JobBERT worker, but introduces
an external dependency that must be asynchronous, cached, and fail-closed.

```text
feed ingest
  -> send normalized unique title to async embedding queue
  -> voyage-4 document embedding, 512 dimensions
  -> cache by {provider, model, input_type, dimensions, normalized_title}

bot / matcher
  -> cache voyage-4 query embedding per distinct role-card hash
  -> compare with all distinct active role-intent vectors
  -> apply the shared role-agnostic fusion for candidate ranking
  -> emit a permissive candidate set (not top-K and not a delivery limit)

hosted verifier
  -> verify only unique candidate {title, role_intent_hash, verifier_version} pairs
  -> direct | compatible | context_required | not_relevant

bot/database
  -> cache the versioned pair decision
  -> apply separate experience/location/type gates
  -> rank admitted jobs
  -> deliver every job that passes; no volume cap
```

The embedding queue should return versioned vectors or candidate hashes; it should not write
unversioned arrays into Mongo. Role vectors are computed once when an intent is created. Adding a
new role phrase or domain requires no role class, job reclassification, or model retraining.

The hosted verifier is asynchronous and fail-closed. A provider outage delays new pair decisions; it
does not fall back to percentile admission. All results are cached so the provider is never called
per subscriber or per notification.

`context_required` is the only path that may later request description evidence. The first fallback
experiment should send the unmodified title plus a bounded raw description prefix. It should not
introduce an LLM summary/compact-JD generation pipeline unless that simpler evidence demonstrably
fails.

## Final embedding runtime decision (2026-09-07)

Select `voyage-4` at 512 dimensions with retrieval input types for the planned production candidate
ranker. Do not deploy this change until the separate admission verifier and end-to-end shadow tests
are complete. The decision follows a same-ledger bake-off over 9,378 reviewed pairs, 71 role intents,
and all four adapter families plus the external stress corpus. With one open role card and the
shared role-agnostic fusion, Voyage 4 reached 0.909 title-disjoint AP and 0.876 entire-role-unseen AP,
ahead of Voyage Lite (0.902 / 0.867), JobBERT-v2 (0.896 / 0.857), and OpenAI large (0.899 / 0.842).

This selects the retrieval/ranking model only. Voyage 4's worst unseen-role precision was 0.774 and
its Workday holdout precision was 0.803, so it is explicitly prohibited from authorizing delivery
by raw cosine, fusion score, percentile, or top-K position.

The production compute contract remains:

```text
feed ingest
  -> normalize unique title
  -> request one voyage-4 document embedding at 512 dimensions
  -> cache by {provider, model, input_type, dimensions, normalized_title}
  -> compare once with the small matrix of distinct active role-card vectors
  -> enqueue only candidate/uncertain unique card pairs for admission verification

onboarding / role-card edit
  -> request one voyage-4 query embedding at 512 dimensions
  -> cache by {provider, model, input_type, dimensions, role_card_hash}
```

No embedding request occurs per user/job notification. Users sharing an intent share its vector and
the cached pair decision. A title is encoded once on feed and a user role card once at
onboarding/edit time. The role count may grow; 71 is the current UI/benchmark set, not an output-head
boundary or category taxonomy.

Keep the existing BGE vectors under their old model namespace during migration; never compare them
with Voyage vectors. A 512-dimensional float32 vector is about 2 KB before BSON overhead. Validate
float16 or int8 quantization against the frozen ledger before changing storage, or keep vectors in a
bounded matcher cache and persist only compact pair results.

Provider failure behavior remains fail-closed: queue and retry new embedding work. Never fall
back to percentile membership, category assignment, or "closest available" delivery. Existing jobs
with cached vectors remain matchable. A model/version change creates a parallel cache namespace and
a controlled re-embedding job; it must not reinterpret old vectors in the new space.

Hosted price was not the deciding factor. Voyage reported 17,940 tokens for the full ledger: about
$0.0011 at Voyage 4's published $0.06/M-token price. Lite costs one third as much, but regular Voyage
4 consistently ranked better on title, unseen-role, and every adapter-family holdout; both costs are
operationally negligible for short titles. OpenAI used 17,269 tokens per complete model/dimension
run and was rejected because it ranked lower while still failing membership calibration. OpenAI
`large` dimensions 768, 1,536, and 3,072 all produced zero viable raw threshold folds.

Embedding cosine plus shared fusion remains candidate generation/ranking only. It must not directly
authorize a send. The next admission experiment is a title-only verifier cached once per normalized
title and role-card hash. This is not per-user neural matching and is not a top-K/daily limiter:
every pair classified `direct` or `compatible` may pass, however many exist. `context_required` alone
may request a bounded raw description excerpt; `not_relevant` fails closed.

References:

- https://docs.voyageai.com/docs/embeddings
- https://docs.voyageai.com/docs/pricing
- https://ai.google.dev/gemini-api/docs/embeddings
- https://ai.google.dev/gemini-api/docs/pricing
- https://ai.google.dev/gemini-api/docs/batch-api
- https://developers.openai.com/api/docs/models/text-embedding-3-large
- https://platform.openai.com/docs/api-reference/embeddings/create

## Compact role-evidence runtime decision (2026-09-08)

The title-only runtime shape above is superseded for final admission, but retained as the first
signal. Exact-source tests recovered public duties for 110 jobs in total: a 15-job hard-boundary set
and 95 of 100 jobs in a deterministic broader sample. On 640 reviewed pairs spanning every one of
the 71 benchmark roles, Voyage 4 ranking AP improved from 0.789 for title only to 0.829 for the
mean of independent title and compact-duty scores. On 61 hard boundary pairs, a Voyage reranker
improved from 0.827 to 0.905 AP when given compact duties.

The feed target is therefore two independent versioned job representations:

```text
RawJob source evidence
  -> deterministic HTML/text cleanup
  -> responsibility/duty section when present
  -> otherwise action-bearing source lines
  -> at most 1,600 characters
  -> role_evidence_text + extraction_route + evidence_hash + evidence_version

normalized title ---------------------------> Voyage 4 document vector
role_evidence_text -------------------------> Voyage 4 document vector
```

The extractor is not a summarizer and receives no target role or user profile. The same evidence is
reused for every role and user. Requirements, seniority, location, employer copy, and benefits must
not be deliberately mixed into the duties field; they already have separate applicability/scoring
channels or are noise for role identity.

Source coverage is now load-bearing. Naukri and Unstop exposed sufficient public text for the
experiment; JobSpy/Niche already carry bounded description text in `RawJob.extra`. ATS currently
does not preserve a description, and Workday reads descriptions for experience without persisting
role evidence. Production integration must close those seams and record evidence as `available`,
`unavailable`, or `pending`; an empty string must never masquerade as a completed extraction.

Do not concatenate both signals and discard the title vector. A composite improved average ranking
but lost recall on some explicit titles, and a max score admitted additional noise. Persist/cache
the vectors independently so candidate retrieval can preserve title recall and the verifier can
consult duties only when necessary.

The feed does not run per-user matching. It embeds each unique title/evidence hash once, in batches,
then exposes versioned vectors to the matcher. Pair verification is also cached by hashes and is
shared across subscribers. Provider failures queue work and fail closed; they do not fall back to
categories, relative percentiles, closest-role assignment, or unverified delivery.

No delivery cap is introduced. The candidate stage may use a permissive relevance floor to avoid
verifying obvious negatives, but never a top-K or daily quota. Every final admitted pair remains
eligible for delivery.

The test collector at `tools/collect_matcher_evidence.py` is research-only and never writes Mongo.
It now supports deterministic role/source-balanced sampling from reviewed JSONL ledgers and
explicit exclusion of earlier evidence sets. Production extraction belongs in the source/pipeline
contract and must receive separate integration tests before it is enabled.

References:

- Voyage query/document embeddings: https://docs.voyageai.com/docs/embeddings
- Voyage joint cross-encoder reranking: https://docs.voyageai.com/docs/reranker
- Voyage batching, pacing, and retry guidance: https://docs.voyageai.com/docs/rate-limits
- JD aggregation and out-of-domain job-title representation:
  https://aclanthology.org/2024.findings-acl.77/

## Runtime checkpoint after implementation — 2026-09-08

The evidence contract is code-complete across ATS, Workday, Niche, and JobSpy source seams, and the
feed/bot intake protocol now acknowledges explicit completed job IDs only. A deferred matcher job
remains `delivered=false`; a legacy 200 response without protocol-v2 identity sets also fails
closed. A delivery-disabled four-adapter run wrote 216 jobs. Evidence was available for 107 and
unavailable for 109; the unavailable half was the newly introduced native Indeed lane, whose
description bypass was found and repaired afterward. New Indeed rows now enter the same evidence
contract; the already inserted test rows are intentionally not rewritten.

The first target-conditioned structured verifier was rejected on development evidence (57.14%
precision, 80.73% recall), and the historical labels contained at least one confirmed corrupt
positive. Therefore this feed contract remains necessary but is not proof that the final admission
stage works. No hosted matcher, retrieval floor, or verifier is enabled in delivery. The next test
changes the verifier architecture rather than adding queries, categories, role expansions, or
another per-role cosine threshold.

## Job-centric verifier outcome — 2026-09-08

The next test retained the feed evidence contract and changed only downstream job understanding.
A target-free extractor reduced 640 reviewed job/intent pairs to 95 unique occupational cards. The
final card schema holds a free-text primary occupation, explicit substantial hybrid components,
supporting functions, specializations, evidence quality, and title specificity. It is not a fixed
role classifier and does not receive the current 71-role picker.

Two target-conditioned generative relation variants were rejected at 74.00% and 81.48%
development precision. Although neutral cards removed most of the first verifier's errors, the
pair model could still contradict the frozen card. The leading runtime candidate therefore uses
Voyage 4 only after extraction: embed the job's clean primary occupation as a document once and the
user's natural-language intent as a query once; compare locally. The development experiment used
217 unique embedding inputs and five batches for 2,019 logical uses. There is no provider call per
subscriber/job pair.

The diagnostic global floor reached 90.63% raw precision / 53.21% recall, but one job-disjoint fold
fell to 80.0% precision. No threshold or delivery behavior is approved. The historical ledger has
a confirmed corrupt positive and scope decisions superseded by later hybrid policy, so tuning on
it stops here. The feed should continue storing bounded evidence unchanged; do not add occupation
extraction, more query roles, categories, or delivery coupling on the feed until one clean,
time-forward four-adapter window passes downstream validation.

## Four-adapter release and bot shadow handoff — 2026-09-08

The frozen V3 window plus the separately frozen Workday supplement passed the predeclared release
gate without changing the extractor, Voyage model, or `0.63802546` floor: 161/164 reviewed
admissions were relevant (98.17% precision; 94.76% Wilson lower bound), and ATS, Workday, niche,
and JobSpy each met their family evidence guard. Architecture calibration is closed.

Runtime card extraction and Voyage matching now live only in the bot's delivery-disabled durable
shadow inbox. The feed remains the single writer of `role_evidence_text` and continues sending the
same versioned payload. It does not call Gemini/Voyage, create user pairs, wait for shadow results,
or alter `delivered` based on them. This preserves one extraction per job, isolates provider rate
limits from source cadence, and avoids duplicating matcher state across services.

A subsequent live-provider smoke ran 16 current dev jobs, balanced four each across ATS, Workday,
niche, and aggregator sources. All 16 reached the bot's evaluated shadow state with zero delivery
effect. This confirms the cross-repository evidence contract and asynchronous provider plumbing; it
does not change feed behavior, matcher constants, or the separately frozen accuracy result.
