# Pipeline audit resolution — 2026-09-10

The feed and bot share one resolution ledger so their delivery contracts cannot drift:

[Read the shared pipeline audit resolution](../../bot/docs/pipeline-audit-resolution-2026-09-10.md)

Feed-specific completed work includes the stale-ATS/fresh-aggregator dedup fix, deferred seen-ledger
writes, edited-title no-op protection, LinkedIn detail grace, source evidence cleanup, location
provenance, and truthful asynchronous-intake logging. The unresolved feed questions (missing duties,
publish-time semantics, and multi-city identity) are recorded in the shared ledger.
