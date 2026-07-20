# Known issues / cleanup backlog

Non-blocking inconsistencies found while writing the docs (2026-07-20). None affect the launch —
the pipeline ingests and runs correctly. Fix these in a future iteration.

## Cosmetic / stale docs

- **`tests/manual_tests/dev_run_once.py` docstring is stale.** The script runs ATS *and* Workday,
  but its docstring still calls it `dev_ats_once.py` and describes it as ATS-only. → Update the
  docstring.
- **Janitor docstring is wrong.** `maintenance.cleanup_stuck_jobs` resets a job stuck in
  `processing` to **`failed`** (the enrichment loop re-picks `failed` jobs), but its docstring says
  it puts them "back to the queue" (implying `pending`). Behaviour is correct; the docstring lies.
  → Fix the docstring.
- **`README.Docker.md` and `DEPLOY.md` are stale.** `README.Docker.md` is default Docker scaffold
  (port 8000, amd64 — wrong for the 9109/arm64 setup); `DEPLOY.md` still calls the deploy "manual"
  when the real trigger is the `production`-branch push (see
  [ci-cd-and-deploy](./ci-cd-and-deploy.md)). → Update or delete both.

## Dead references

- **Legacy `low_signal` / `ghost` values are still referenced.** The pipeline no longer emits
  `quality_tier=low_signal` or a `ghost` reason (both schemes were retired — see
  [decisions-log](./decisions-log.md)), but the delivery worker still filters
  `quality_tier != low_signal` and the metrics `reason` label enum still lists `ghost`. Harmless
  (they never match now), just confusing. → Remove the dead references.

## Worth verifying (possible data impact)

- **`total` vs `total_count` drift between the two importers.** `tools/cc_duckdb_import.py` seeds
  new boards with `$setOnInsert: {total_count: 0, india_count: 0}` (matching the catalog schema the
  registry reads), but `tools/bigquery_import.py` seeds `{total: 0}` — the wrong field name. The
  ~1,682 BigQuery-seeded boards therefore carry an unused `total: 0` and are missing
  `total_count`/`india_count`. Low impact (these are seed-only values that polling overwrites), but
  a real inconsistency. → Unify `bigquery_import.py` to `total_count`/`india_count`; optionally a
  one-line Mongo `$rename` on the existing docs.

---

## Not a code issue, but a launch checklist item

- **Delivery is flag-gated OFF.** As of 2026-07-20 the prod `jobs` collection shows ~780 jobs/day
  ingested but `delivered = 0` — `DELIVERY_ENABLED` (and the per-source `*_DELIVER` flags) default
  to `0`. Set them to `1` in the Vault env to actually push jobs to the bot. See
  [configuration](./configuration.md) and [delivery](./delivery.md).
