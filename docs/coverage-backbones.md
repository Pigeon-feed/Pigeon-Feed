# Provider-native coverage backbones

Coverage and matching are separate responsibilities. These source roots answer only: **where can
the feed observe the provider's market?** They do not label a job, choose a user, cap delivery, or
stand in for the matcher. Query origin is retained as provenance; title and bounded responsibility
evidence remain the matching inputs.

The shipped catalog contract is `coverage-backbones/2026-09-20-v1`, implemented in
[`src/sources/coverage_catalogs.py`](../src/sources/coverage_catalogs.py). Provider candidates are
validated and reconciled atomically by [`src/registry/catalogs.py`](../src/registry/catalogs.py).
An incomplete or malformed refresh keeps that provider's last-known-good generation.

## Backbones by provider

| Provider | Delivery-capable backbone | Residual controls |
|---|---|---|
| Naukri | all 30 provider-native department roots, India-wide | older keyword roots, delivery-disabled |
| Indeed | blank-query India search with bounded date/cursor traversal | named queries, delivery-disabled |
| LinkedIn | blank-keyword searches over 36 Indian state/UT shards | nationwide and named-role controls, delivery-disabled |
| Internshala | complete native jobs and internships navigation taxonomies | retained validated narrow roots, delivery-disabled |
| Cutshort | all 18 official broad/tag roots from the pageable catalog | narrow historical skill roots, delivery-disabled |
| Unstop | native jobs and internships roots, 100 results per page | none required for initial backbone |

LinkedIn is geographically sharded because its blank nationwide surface truncates before it
represents the whole country. This is retrieval partitioning, not a location preference. Naukri's
department roots and the two niche taxonomies are provider-owned navigation, so a newly added
provider domain can enter without waiting for us to invent a role query.

## Delivery-disabled comparator

`listing_targets.delivery_enabled` is enforced at claim/ingest time by the continuous dispatcher.
A control target is fetched and measured but cannot write a deliverable job. Its purpose is to
answer whether a residual query adds fresh unique supply beyond the broad backbone. Promotion is a
catalog decision backed by repeated evidence, never an automatic reaction to one high-volume run.

This mechanism is not a per-user or global volume limiter. If 200 jobs pass truth, applicability,
and relevance, all 200 remain eligible for delivery.

## Operational rules

- Catalog version changes must be explicit; the same version with different content is rejected.
- Catalog adoption is per provider, so one broken taxonomy cannot block healthy siblings.
- Broad roots get normal dispatcher priority. Controls use the same bounded routes without being
  able to leak into delivery.
- Request cost, unique fresh yield, overlap, and overdue age are the coverage metrics. Raw result
  count alone does not justify another query.

Scheduling and leases are documented in
[continuous-source-dispatcher](continuous-source-dispatcher.md); provider parsing remains in
[sources and adapters](sources-and-adapters.md).

## Catalog adoption and capacity

Cutshort and Wellfound have provider-owned remote taxonomies, but boot never waits on those remote
services. Startup validates and reconciles only the cached last-known-good catalog. A malformed or
missing cache cannot shrink an already-active provider manifest. Separate weekly maintenance units
fetch the remote catalog through the same persisted request-rate gates as ordinary work, validate
the whole candidate, and atomically commit both the cache and provider manifest. A failed fetch,
undersized taxonomy, changed same-version payload, or capacity rejection leaves both old records
untouched.

Every manifest candidate is checked against the combined active workload before activation. The
check includes direct-request demand, LinkedIn/Naukri phone demand, Wellfound's 30-second route, and
the fixed ATS/Workday/detail reserve. A catalog that does not fit the approved A22 envelopes is
rejected rather than creating an impossible schedule.

Unstop uses the measured 100-row page contract. Repeated live comparisons against 30-row paging
passed the A29 multi-window, fresh-native-ID gate with equal-or-better recall and substantially fewer
requests. The two traversals are not run permanently in parallel.
