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

### `published_time` is real-datetime-or-None
**Decision:** adapters normalize each source's date to a real datetime or `None` — never `now()`.
**Why:** a faked date poisons the freshness gate (an old job would look new and get pushed).
**Status: Active.**

---

## LinkedIn / the JobSpy tier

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
`OCI_SECRET_ID`. **Why:** explicit deployed-commit pointer; never build on the 2 GB box; no secrets
on disk. **Status: Active.** See [ci-cd-and-deploy](./ci-cd-and-deploy.md).
