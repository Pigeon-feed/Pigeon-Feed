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
  **niche** (`src/adapters/niche.py`), **naukri** (`src/adapters/naukri.py`), **wellfound**
  (`src/adapters/wellfound.py`). When any board they read returns a non-string `title`/`location`
  (or a bad `posted`), the whole source run aborts and its breaker trips.
  → Before bringing a source online, wrap its per-item loop body in try/except (skip + count the
  bad row) or `str(...)`-coerce the raw fields the way **jobspy** already does
  (`src/sources/jobspy.py` `_clean`/`str(...)` - the safe reference pattern).

  Already fixed for the ENABLED sources (2026-07-23): `pipeline.ingest` now skips + counts a
  `malformed` record instead of aborting the batch; `normalize_job_type` coerces a non-string
  type to a safe default; the ATS + Workday adapter loops `str(...)`-coerce `title`/`location`;
  and `parse_relative_date` no longer throws on a non-string.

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
