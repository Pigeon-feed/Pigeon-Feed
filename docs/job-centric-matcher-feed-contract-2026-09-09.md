# Feed contract for the production job-centric matcher

Status on 2026-09-10: **implemented; local embeddings removed; final development E2E is recorded
below. Deployment remains a separate founder decision.**

## Ownership boundary

The feed maximizes recall of legitimate fresh India-relevant jobs. It never assigns a category or
canonical role and never calls Groq, Voyage, or a local embedding model. For each retained job it:

1. preserves title, source, URL, company, location, job type, experience provenance, and discovery
   provenance;
2. deterministically extracts up to 1,600 role-neutral characters from the source's duties/
   responsibilities section;
3. stores evidence text, status, route, content hash, and extractor version;
4. computes the shared versioned occupation-card library keys and performs one fail-open local
   SQLite lookup;
5. attaches a validated exact/structural card envelope on a hit, otherwise changes nothing; and
6. writes the processed job and submits it through the one existing batched delivery worker.

The feed never generates a semantic answer. Its permanent library contains only cards already
validated by the bot and synchronized back through Mongo. The bot owns target-free occupation
extraction, hosted embeddings, retrieval, reranking, hard
applicability, deduplication, ordering, and Telegram delivery. Query text, slugs, adapters, and
source families are discovery provenance only and must never become matcher labels.

## Resource contract

The 1 GB / 1 OCPU / 2 GB-swap OCI feed server loads no embedding or language model. `fastembed`,
ONNX Runtime, the local embedding module/config/schema fields, model-cache Docker volume, startup
preload, inline embedding, and embedding backlog were removed. The pipeline writes and delivers a
job even when responsibility evidence is unavailable; the bot's card policy then explicitly sees
title-only/weak evidence rather than a fabricated summary.

The permanent library is [`src/database/occupation_card_library.py`](../src/database/occupation_card_library.py), a
separate WAL-mode SQLite file on the persistent volume. Only canonical exact and exact reordered
evidence-unit multiset matches are authoritative. Lookup/corruption/lock failures send the ordinary
payload and never block intake. Five-minute maintenance imports at most 64 pending Mongo cards,
commits SQLite before acknowledgement, and replays safely after a crash. Daily integrity,
free-space, checkpoint, and SQLite Backup API work protect the accumulated optimization; reviewed
quarantine/supersede operations retain the correction history.

Delivery is one HTTP request per ingest batch (up to 5,000 jobs at the bot boundary), not one
request per job. A bot `accepted_id` means the durable matcher owns that job. Failed/deferred IDs
remain undelivered in the feed and follow the existing retry path. The feed does not wait for
provider inference or Telegram.

## Coverage contract

ATS and Workday provide broad employer-board discovery. Niche and JobSpy use broad/generic
backbones plus bounded residual queries where a board's generic surface lacks depth. There is no
finite query set that proves all jobs on LinkedIn, Indeed, Naukri, or any aggregator. The
delivery-disabled coverage comparator measures incremental unique jobs, overlap, saturation,
latency, and resource cost before a residual query is added or replaced.

The matcher is independent of how a job was discovered. Increasing niche/JobSpy query breadth or
adding a new platform needs no matcher category change: the same title + bounded duties contract
flows into the open-vocabulary bot pipeline.

Generic pages and residual queries have complementary jobs. Broad surfaces cheaply discover new
domains; carefully chosen residual queries add depth for current demand (currently tech-leaning)
without multiplying every role × city target. Query widening changes supply, never relevance
thresholds and never notification quotas.

## Deployment order and prerequisites

- Deploy the bot's enforced durable matcher before or together with this feed revision. The feed
  no longer supplies the vector required by the legacy bot path.
- Keep `DELIVERY_ENABLED` and the single pusher/worker ownership rules unchanged.
- Verify the bot health endpoint and shared development/production database contract before
  enabling delivery.
- Keep normal source cadence, jitter, proxy health, circuit breakers, and seen caches. Matcher
  validation never justifies resetting production caches or inflating query cadence.
- `DEV_DELIVER_LIMIT` in `tests/manual_tests/dev_run_once.py` is a manual-test payload bound only.
  It is not a production or per-user matching limit.

## Final development E2E

Completed on 2026-09-10:

- ATS ran eight forced boards and Workday ran one selected board; both were valid-empty on this
  tick. JobSpy completed four of five targets and wrote 43 new jobs from LinkedIn/Naukri results.
  Niche's initial Cutshort detail pass timed out; the bounded retry completed three of three
  targets and fetched 43 Internshala plus three Cutshort jobs, all deduplicated as existing rows.
- The delivery worker submitted 25 real jobs accepted by the bot's durable matcher (12 Workday,
  10 Naukri, three Internshala). A marked positive test job proved the remainder of the real path:
  Groq 120B occupation card, Voyage-4-lite retrieval, rerank-3 admission, applicability, outbox,
  development Telegram, and a durable pushed event.
- The cleaned feed suite passed **2,252 tests**; the paired bot suite passed **1,247 tests**.

These results prove adapter execution and service wiring, not universal platform coverage. LinkedIn
and other aggregators expose sampled search surfaces; residual-query changes remain comparator-led.
No production deployment or commit was performed.
