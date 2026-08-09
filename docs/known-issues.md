# Known issues / cleanup backlog

Non-blocking inconsistencies found while writing the docs (2026-07-20). None affect the launch —
the pipeline ingests and runs correctly. Fix these in a future iteration.

## Resilience - one bad external field can crash a whole source run (partially fixed 2026-07-23)

- **Unguarded per-item loops in the DISABLED source adapters - fix before enabling each one.**
  Root cause of the 2026-07-23 incident: a Keka-family ATS board returned `job_type` as a numeric
  `2`; the per-record build was unguarded, so that single job raised, aborted the ENTIRE ATS run,
  and after 3 consecutive runs tripped the source circuit breaker (admin-alerted). The same shape
  of bug - `(field or "").strip()` on a raw API value in a per-item loop with no try/except, plus
  `parse_relative_date` on a non-string - still exists in the adapters that are currently OFF:
  **niche** (`src/adapters/niche.py`) and **wellfound** (`src/adapters/wellfound.py`).
  (`src/adapters/naukri.py` was deleted 2026-08-08; the client that replaced it coerces its raw
  fields with `str(...)` and drops an unusable row rather than raising.) When any board they read returns a non-string `title`/`location`
  (or a bad `posted`), the whole source run aborts and its breaker trips.
  → Before bringing a source online, wrap its per-item loop body in try/except (skip + count the
  bad row) or `str(...)`-coerce the raw fields the way **jobspy** already does
  (`src/sources/jobspy.py` `_clean`/`str(...)` - the safe reference pattern).

  Already fixed for the ENABLED sources (2026-07-23): `pipeline.ingest` now skips + counts a
  `malformed` record instead of aborting the batch; `normalize_job_type` coerces a non-string
  type to a safe default; the ATS + Workday adapter loops `str(...)`-coerce `title`/`location`;
  and `parse_relative_date` no longer throws on a non-string.

## JobSpy / LinkedIn tier — open before or soon after enabling

- ~~Naukri holds 588 proxied targets that cannot succeed.~~ **FIXED 2026-08-08.** The `406` was
  never a captcha: the endpoint gates on one computable header. Naukri now runs on its own client
  inside this tier and returned 692 jobs on its first live run. See
  [sources-and-adapters.md](./sources-and-adapters.md).
- **A rotated `nkparam` key would look exactly like throttling.** `406` means both "this IP has
  been asked too much" (the normal case, measured) and "your token is structurally wrong" (what
  happens if Naukri rotates the RSA key or changes the plaintext). The client maps it to BLOCKED,
  which is right for the common case, so a key rotation would present as a permanently blocked
  source rather than an alert. The distinguishing signal is that a rotation fails on EVERY proxy
  at once and never recovers -- nothing watches for that yet.
- **The per-IP volume ceiling is bounded but not pinned, and recovery is slow.** Measured
  2026-08-08:

  Watched for **three hours** afterwards, one probe every four minutes:

  | IP | volume spent | outcome over the 3h watch |
  |---|---|---|
  | proxy 2 | light use only | clean throughout |
  | proxy 1 | 400 requests in 20 min (~1,200/h) | **never stabilised** -- still alternating 200/406 at the 3h mark |
  | laptop | ~2,000 requests over the session | **refused for the entire 3 hours** (~4h since throttle), no recovery at all |

  So the wall is cumulative per IP, the block long outlives the burst that caused it, and a
  heavily burned IP does not come back the same working day. An earlier note here said it
  "clears gradually" -- that was written from the first 40 minutes and was too optimistic.

  **Production is far under it.** 147 Naukri targets polled every ~1.9h at ~1 request each is
  **~41 requests/hour/phone on two phones** (83 on one) -- roughly 3% of the rate that caused
  trouble. `Config.PROXY_SITE_HOURLY_CAP` rests a phone at 300/h so a runaway matrix cannot reach
  the wall either. What is NOT yet proven is a full day at production volume; the measurements
  above are burst tests, and only a soak will confirm there is no daily ceiling underneath.
  This matters more than it looks: a mobile IP cannot be rotated on demand -- it needs airplane
  mode on a phone somebody is using -- so a burned IP cannot simply be replaced.
- **The classifier over-keeps on Naukri, and it is the ONLY coverage gap left.** Measured against
  a keyword-less, department-less city feed (see below), coverage is **182/190 = 95.8%** -- and all
  8 misses are our own classifier's false positives, not jobs Naukri hid: "Environmental
  Engineer", "Assistant Highway Engineer", "Graduate Engineer" at a construction firm,
  "Estimation and Planning Engineer" at a property developer, "Inside B2B Sales Executive". Of the
  real tech jobs in that sample we found **182 of 182**. So the work left is precision, not reach.
- ~~~1.5% of Naukri rows are not software jobs.~~ **FIXED 2026-08-08.** `NON_TECH_RE` gained the
  trade disciplines and an `(ing)?` on each (the alternation sits inside `\b(...)\b`, so
  "mechanical engineer" could never match "Mechanical ENGINEERING Professional"), plus a small
  `HARD_NON_TECH_RE` checked BEFORE the bucket match -- needed because "HVAC Application
  Engineer" was kept by the `application engineer` bucket at step 1, before any veto ran.
  Validated against 4,601 stored jobs from 8 sources: **11 changed, all correct drops, none newly
  kept, none re-bucketed**, and all 36 hand-picked risky tech titles survived (Site Reliability
  Engineer, Software Engineer - Pharma Domain, Broadcasting Platform Engineer).
  **Residual: one title**, "Manager QA(Biotech)". Vetoing "biotech" outright would drop a real
  "Biotech Data Scientist", so the dual-use domains are deliberately left out of both lists.
- **One phone does not meet the freshness target at the current matrix size.** 1,752 LinkedIn
  targets need two healthy devices: 2 phones give a 1.42h hot interval (~2.0h worst
  posted→delivered), 1 phone gives 2.47h (~3.05h, over). The promise holds in the normal state
  and degrades on a single phone — a deliberate trade against permanently capping coverage.
- **Cold start is ~2.8h per sweep** (every row new, so ~12 requests per target instead of ~2.7).
  One-time and self-resolving, but the first day is slower than steady state.
- **Coverage is ~85%, not 100%.** Measured against an independent sample for one city; the
  residual is a long tail with no family left (`Oracle Fusion HCM`, `Oracle EPM`, `MDM
  Developer`). Those Oracle terms scored *marginal* (4–7 kept-new) rather than ADD, so they are
  headroom rather than an oversight.
- **`linux administrator` classifies as ui/ux and product design.** A classifier bug, not a
  search one: it inflates that bucket and hides an infrastructure term.
- **The `broken` verdict has never fired against the live board.** Every other verdict was
  confirmed live; `broken` (markup changed) is verified only synthetically.
- **No multi-day soak has been run.** Everything is single-run plus a validated lag model. The
  steady-state distribution needs the scheduler running for hours, which belongs after merge
  behind `JOBSPY_DELIVER=0`.

## Cosmetic / stale docs

- **`tests/manual_tests/dev_run_once.py` docstring is stale.** The script runs ATS *and* Workday,
  but its docstring still calls it `dev_ats_once.py` and describes it as ATS-only. → Update the
  docstring.
- **Janitor docstring is wrong.** `maintenance.cleanup_stuck_jobs` resets a job stuck in
  `processing` to **`failed`** (the enrichment loop re-picks `failed` jobs), but its docstring says
  it puts them "back to the queue" (implying `pending`). Behaviour is correct; the docstring lies.
  → Fix the docstring.
- **`DEPLOY.md` is stale.** It still calls the deploy "manual" when the real trigger is the
  `production`-branch push (see [ci-cd-and-deploy](./ci-cd-and-deploy.md)). → Update it.
  (`README.Docker.md` was the other half of this item; it was default `docker init` scaffold
  referencing port 8000 / amd64 and was deleted on 2026-08-02. `README.md` now carries the real
  entry points.)

## Dead references

- **Legacy `low_signal` filter still in the delivery worker.** The pipeline no longer emits
  `quality_tier=low_signal` (retired — see [decisions-log](./decisions-log.md)), but the delivery
  poll still carries `quality_tier != "low_signal"` (`src/delivery/worker.py`). Harmless (it's
  fail-open and never matches a current doc), just confusing. → Remove it.
  (Reviewed 2026-07-23: the previously-noted `ghost` value in the metrics `reason` label is no
  longer present in `src/metrics.py` — only the delivery-worker filter remains.)

## Worth verifying (possible data impact)

- **`total` vs `total_count` drift between the two importers.** `tools/cc_duckdb_import.py` seeds
  new boards with `$setOnInsert: {total_count: 0, india_count: 0}` (matching the catalog schema the
  registry reads), but `tools/bigquery_import.py` seeds `{total: 0}` — the wrong field name. The
  ~1,682 BigQuery-seeded boards therefore carry an unused `total: 0` and are missing
  `total_count`/`india_count`. Low impact (these are seed-only values that polling overwrites), but
  a real inconsistency. → Unify `bigquery_import.py` to `total_count`/`india_count`; optionally a
  one-line Mongo `$rename` on the existing docs.

---

## Delivery status (updated 2026-07-23)

- **Delivery is now ENABLED.** Previously (2026-07-20) it was gated OFF (`DELIVERY_ENABLED=0`,
  `delivered = 0` despite ~780 jobs/day ingested). It now runs in prod: `DELIVERY_ENABLED=1` with
  `ATS_DELIVER=1` / `WORKDAY_DELIVER=1`. Freshness caveat to watch now that it is live: the
  delivery poll only pushes jobs whose `published_time` is within `MAX_DELIVER_AGE_HOURS` (24h) -
  a job with a null/missing posting date is stored but NEVER delivered (Mongo `$gte` skips nulls),
  and a board whose posting is older than 24h is stored but not pushed. See
  [configuration](./configuration.md) and [delivery](./delivery.md).
