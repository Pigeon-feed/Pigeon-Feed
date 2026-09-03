# PigeonFeed — agent & developer guide

**Read this first.** This is the hub for the FEED service. Each topic below links to a focused
page in [`docs/`](./docs/). Ground everything in the actual source — the `.plan/` specs contain
*superseded* designs; the code is the truth.

---

## What the feed is

A **jobs-ingestion pipeline**. It fetches job postings from company ATS platforms (Greenhouse,
Lever, Ashby, SmartRecruiters, Workable, Breezy, iCIMS, Trakstar Hire, SuccessFactors,
HireBridge, Taleo, plus
India-native Keka/Zoho/greytHR/Zappyhire), the two enterprise board kinds **Workday** and
**Oracle Recruiting Cloud**, and RSS/Google-Alerts feeds; **filters them to India-relevant tech
jobs**; and hands the survivors to the **bot**, which does per-user matching and Telegram
delivery.

**Goal:** be the reliable, fresh, India-tech supply side — maximize *recall* of real jobs into a
shared corpus, and deliver the fresh ones instantly. Precision (who sees what) is the bot's job.

### Where it sits (two-service system)

```
FEED (OCI, 1GB ARM box)                         BOT (Render)
  adapters → pipeline → jobs (Mongo) ──shared──► per-user matching, caps, dedup
                          │                      Telegram delivery
                          └── delivery worker ──HTTP POST /api/v1/job-alert──►
```

- The feed and bot share the **MongoDB `jobs`** collection and communicate over **HTTP**
  (`POST {BOT_SERVICE_URL}/api/v1/job-alert`, bearer `WORKER_API_KEY`).
- The feed runs on an **OCI 1 GB ARM** box (1 OCPU, 1 GB RAM, **2 GB swap**); the bot runs on **Render**.

  The swap is what makes 1 GB workable, and it changes which failure to watch for. With swap the box does not usually OOM-kill; it slows down. On a single core that shows up as ticks taking longer and the scheduler falling behind, not as a crash — so **memory pressure here presents as a latency problem**, and the thing to read is tick duration and queue lag rather than any kill counter.
- Feed **delivers**; bot **matches and delivers per user** (per-user delivery exclusion is
  backed by the bot's `pushed` event ledger; no caps).

See [docs/architecture.md](./docs/architecture.md) for the full picture.

---

## Run / build / test

- **Package manager:** `uv`. Install: `uv sync --frozen`. Python 3.12 (pinned `>=3.12,<3.13`).
- **Tests:** `uv run pytest -q`. CI runs the same with `DEVELOPMENT_MODE=1` (mongomock, no creds).
- **Run locally:** `DEVELOPMENT_MODE=1 ... ./.venv/Scripts/python.exe main.py` — see
  [docs/dev-runbook.md](./docs/dev-runbook.md) for the full env and the two-service wiring.
- **Manual one-shot test:** [`tests/manual_tests/dev_run_once.py`](./tests/manual_tests/dev_run_once.py)
  bootstraps the registry, forces N India boards due, runs ATS + Workday once, embeds, and
  delivers immediately (no 30-min scheduler wait).
- **`DEVELOPMENT_MODE`:** `1` selects `*_DEV` creds and skips OCI Vault; prod (`0`) self-hydrates
  from Vault via `OCI_SECRET_ID`.
- **After changing code**, keep it grounded — read the source, not the specs.

---

## Guardrails an agent must NOT break

These are load-bearing invariants. Violating one is a real incident, not a style nit.

1. **Everything is flag-gated OFF by default.** Every source (`*_ENABLED`) and delivery
   (`DELIVERY_ENABLED`, `*_DELIVER`) defaults off. A fresh boot fetches and delivers *nothing*
   until flags are flipped. Don't change a default to on. ([configuration](./docs/configuration.md))
   A new switch must also be added to `src/config_report.py`, or it is invisible after a deploy
   — a test fails if you forget.
2. **Fail-open on infra errors.** Health writes, admin alerts, embeddings, and the metrics server
   are best-effort — an infra/observability failure must never break the pipeline run. Per-source
   `try/except` isolation means one broken adapter can't affect the others.
   ([architecture](./docs/architecture.md))
3. **Word-bounded regex, never substring.** `is_india`, `classify_category`, intern/fresher
   patterns are boundary-anchored. The `.net` / `intern` / airport-code (`blr`/`del`/`amd`) bug
   family comes from substring matching — do not relax these.
   ([pipeline-and-filtering](./docs/pipeline-and-filtering.md),
   [sources-and-adapters](./docs/sources-and-adapters.md))
4. **`RawJob`/`published_time` is real-datetime-or-`None`, never `now()`.** A faked date poisons
   the freshness gate (old jobs would look new and get pushed). Each adapter normalizes its own
   source's date; unknown → `None` (stored, never delivered). ([sources-and-adapters](./docs/sources-and-adapters.md))
5. **Metrics label only bounded enums (the cardinality law).** `source`/`category`/
   `experience_band`/`reason`/`status`/`stage` — **never** `job_id`/`url`/`company`/`user_id`.
   Unbounded labels explode series/stream counts. ([observability](./docs/observability.md))
6. **Single writer / single pusher.** Only the pipeline writes `jobs`; only the delivery worker
   pushes to the bot; stages coordinate through `jobs.status`. Don't add a second write or push
   path (the old in-fetcher push was removed for this reason). ([delivery](./docs/delivery.md))
7. **Strong seams, dumb fillings.** Spend design budget on the **data model** (`RawJob`,
   `JobSchema`), the **API contracts** (feed↔bot, registry↔catalog), and **module boundaries**
   (fetch-only adapters, single-writer pipeline). Keep the per-source/per-stage internals simple.

---

## Map / table of contents

| Page | What it covers |
|---|---|
| [architecture.md](./docs/architecture.md) | The 4-stage flow, scheduler, per-source isolation + circuit breaker, `run_context`/`run_id`, the RSS/enrichment path, two-service placement. |
| [sources-and-adapters.md](./docs/sources-and-adapters.md) | The fetch-only `SourceAdapter` contract, `RawJob`, **the rule for what a new platform costs** (fetcher vs. board kind vs. listing target) and the checklist for each, per-platform handling (ATS/Workday/Oracle/JobSpy/Naukri/Niche/Wellfound), ETag/304, N+1 avoidance, the India gate, why tiered structured ingestion (not a browser/VLM agent). |
| [platform-candidates.md](./docs/platform-candidates.md) | **Read before proposing a new platform.** What was investigated and what came of it — including the ones NOT built (HireBridge blocked at the edge, Taleo's session-bound POST API, micro1 having no public surface at all) with the evidence, so the same probing is not repeated. |
| [pipeline-and-filtering.md](./docs/pipeline-and-filtering.md) | The single-writer gauntlet (normalize→classify→scam→dedup→write), scam-only hard drop, recall-corpus/precision-delivery, categorization, the gap-aware ledger. |
| [registry-and-scheduler.md](./docs/registry-and-scheduler.md) | The two-store model (Mongo catalog vs local SQLite), the Hybrid Priority Scheduler, `next_poll_at`, failure backoff, dormant self-prune, bootstrap + fingerprint-gated reconcile. |
| [niche-adapter.md](./docs/niche-adapter.md) | The Unstop/Cutshort/Internshala tier: the SQLite listing queue + seen-URL cache, why an unsorted listing pins every page at the freshness tier while a recency-ordered one may decay, page discovery, the Cutshort two-step and its soft-404 trap, and per-job `extra` instead of batch `source_scoped`. |
| [source-pacing-and-server-split.md](./docs/source-pacing-and-server-split.md) | Why every source is a small tick + bounded batch (the 30-min/800-board tick was the periodic CPU spike, and the ATS queue ran ~8x oversubscribed), the sizing rule, the `board_tick_backlog` signal, and the plan for moving the headed-browser sources to a second OCI server. |
| [jobspy-adapter-design.md](./docs/jobspy-adapter-design.md) | **Built, not yet enabled.** The plan for the LinkedIn/Indeed/Naukri tier: why it is the highest-value source (70-80% of Indian companies), the measured failure surface (Naukri answers a block with 0 rows and NO exception), the mobile-proxy constraints and priority/fallback rules, why the search matrix is nowhere near saturated, and the seam that lets a site move off python-jobspy later. |
| [linkedin-adapter.md](./docs/linkedin-adapter.md) | **Built, not yet enabled.** LinkedIn no longer uses python-jobspy — the library loses the posting date on ~98% of fresh jobs, skips whole ranges of results while paging, and hides refusals. Holds the field comparison, the verdict table, why experience is BOUGHT with a second request, the measured coverage (62% → 85% against an independent sample), the queue-lag model behind the freshness promise, and the defects only a real phone could surface. |
| [sources-and-adapters.md](./docs/sources-and-adapters.md) — Naukri section | **Built, not yet enabled.** Naukri no longer needs a headed browser, xvfb, or a second server. Its `406 recaptcha required` was never a captcha: the API gates on ONE header that turns out to be `base64(RSA("v0|<ms>|121_srp"))` against a key shipped in the page bundle. Holds why the search row needs no second request (exact `createdDate`, inline experience and JD, 100 rows/request), how the department taxonomy buys coverage the keyword matrix cannot, why it needs one location instead of twelve, and the per-IP volume limit that 406 actually signals. |
| [source-hardening-checklist.md](./docs/source-hardening-checklist.md) | **Read before hardening any new source.** The reusable checklist distilled from Indeed: harvest once and score offline, read the raw payload rather than the library's model (python-jobspy discarded the timestamp AND the city Indeed sent), tell a block from a dead proxy from a quiet day, measure coverage by saturation rather than volume, audit what a drop rate is actually dropping, and the recurring traps each of which cost a live bug. |
| [board-discovery.md](./docs/board-discovery.md) | The two offline tools (BigQuery/HTTP-Archive + Common Crawl/DuckDB), no geo/rank hard-filter, retired approaches, the HTTP-Archive homepage-crawl ceiling. |
| [delivery.md](./docs/delivery.md) | The single paced pusher, the feed↔bot contract + payload, freshness gate, instant-not-digest, the split anti-spam responsibility. |
| [observability.md](./docs/observability.md) | Canonical wide events, metrics + the cardinality law, the `/metrics` pull server (Pushgateway rejected), host-native Grafana Alloy setup, split alerting. |
| [ci-cd-and-deploy.md](./docs/ci-cd-and-deploy.md) | The production-branch model, the test→build(arm64→GHCR)→deploy(SSH, health-gated) chain, OCI Vault self-hydration + the secrets-injection fix, the requirements.txt drift-guard. |
| [configuration.md](./docs/configuration.md) | Reference tables of every important env knob + default + meaning, grouped by area. |
| [data-model.md](./docs/data-model.md) | Mongo collections (`jobs`/`seen_jobs`/`source_health`/catalog/`registry_meta`) + the SQLite registry tables; the M0-strain premise correction. |
| [dev-runbook.md](./docs/dev-runbook.md) | Running the pipeline locally end-to-end, env flags, registry bootstrap, dev (720h) vs prod (24h) freshness, watching fetch→process→push. |
| [decisions-log.md](./docs/decisions-log.md) | Chronological decisions with Active/Superseded status — the superseded designs are marked so no one revives them. |

---

## Repo landmarks

- [`main.py`](./main.py) — the scheduler wiring (all jobs + gates).
- [`src/orchestrator.py`](./src/orchestrator.py) — the `SOURCES` registry + isolated `run_source`.
- [`src/pipeline/`](./src/pipeline/) — the single-writer ingest gauntlet.
- [`src/registry/`](./src/registry/) — the SQLite polling engine + HPS.
- [`src/delivery/`](./src/delivery/) — the single pusher + bot client.
- [`src/config.py`](./src/config.py) — `Config`, OCI Vault load, logging, `run_context`.
- [`src/database/`](./src/database/) — Mongo access + schemas.
- [`tools/`](./tools/) — offline operator scripts, run by hand and never by the server: board
  discovery/refresh (`refresh_boards.py` is the monthly entry point for the slug-shaped
  platforms; `oracle_discover.py` is the separate entry point for Oracle Recruiting Cloud,
  whose boards are a (host, site) pair rather than a slug) and the RSS feed helpers.
