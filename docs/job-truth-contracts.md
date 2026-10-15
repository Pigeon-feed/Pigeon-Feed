# Job truth contracts

The feed resolves three kinds of source truth before it performs costly normalization or sends a
job to the bot. The implementation entry point is
[`pipeline._prepare()`](../src/pipeline/pipeline.py); the shared contracts live in
[`location_contract.py`](../src/pipeline/location_contract.py),
[`freshness.py`](../src/pipeline/freshness.py), and
[`identity.py`](../src/pipeline/identity.py).

## Location

`job-location/v1` separates physical places, work mode, remote scope, display text, and India
eligibility. Missing evidence stays missing; it never becomes `India`. Eligibility is tri-state:

- `eligible`: source evidence proves an Indian place/country, an allowed global remote role, or a
  verified India-native marketplace context;
- `ineligible`: the source proves foreign-only work;
- `unknown`: the location is absent, opaque, or conflicting. It is retained for review/repair but
  is not delivered as India.

Structured source locations are preserved as ordered `places`; the scalar `location` remains only
as a backward-compatible display. Global adapters use the same parser instead of their own Boolean
gates. The delivery worker requires `india_eligibility=eligible` for v1 rows.

## Publication freshness

[`freshness.evaluate()`](../src/pipeline/freshness.py) selects one approved source clock and stores
the resulting boundary once. LinkedIn, Indeed and Naukri use a 12-hour high-traffic window;
LinkedIn's relative-hour values use a conservative 11-hour boundary from the parsed estimate to
account for rounding. Other exact-time sources use 24 hours. Verified ATS/platform calendar dates
use 48 hours from the start of their UTC day. Zoho, Workable, Workday, Oracle,
iCIMS, Taleo, Trakstar, and HireBridge always have day precision; Indeed's rounded
00:00/04:00/05:00 UTC publication stamps are also dates, while its other publication stamps
can be exact. An entirely ambiguous Zoho date order remains
unresolved. Greenhouse uses `first_published`, greytHR uses only
`published_on_career_page`, Internshala uses its URL epoch, and Naukri's `createdDate` is explicitly
source activity rather than an invented original publication time; the clock type is unchanged by
the shorter delivery window. Unstop uses `approved_date`
or `posting_date` for publication and keeps `updated_at` only as a separate refresh clock.
Cutshort's native ID gives source entity creation, so its basis is `source_created`; the bot
labels that clock **Listed** instead of **Posted**.

Adapters preserve `source_posted_value`, `publication_precision`, and
`publication_provenance` on each row before parsing erases the source's granularity. The
LinkedIn detail queue carries these fields into restart replay. The bot reads the same precision
from live delivery, onboarding results, and durable matcher recovery; missing or unknown
precision displays a date without a clock.

Every later stage consumes persisted `deliverable_until`; it does not independently recalculate a
generic age. The durable detail ledger stores an indexed epoch projection of that same value so
known-expired work can close before route selection. Missing, malformed, or materially future
source time is non-deliverable.

## Identity and revisions

`source-listing/v1` uses `source + source account/tenant + native listing ID`. A proven canonical
posting URL is allowed only for sources whose contract does not require a native ID. Missing a
required ID is a visible `identity_unresolved` decision, never a company/title fallback.

The four identity levels are deliberately separate:

1. `source_listing_key` identifies one platform row and remains stable through title/location edits.
2. `opening_id` exists only with authoritative employer-scoped requisition evidence.
3. `campaign_episode_id` is a conservative, source-scoped repeat-advert signature requiring an
   exact substantial duties fingerprint plus employer, title, place/work-mode, and apply evidence.
4. `delivery_identity` chooses opening, then campaign, then source listing. It is sent to the bot.

[`Database.classify_listing_stubs()`](../src/database/db.py) performs one bulk novelty read before
expensive job construction. Unchanged polls stop there. A material edit updates the same job and
appends bounded revision history. A new native ID inside an evidence-backed active campaign is
stored as an observation with a durable suppression decision, but is not delivered again. The old
`dedup_key` remains diagnostic only; it is not a pre-storage company/title deletion rule.

## Cheap-gate order

For every adapter batch, [`pipeline.ingest()`](../src/pipeline/pipeline.py) now runs:

1. required title/URL check and within-batch source-identity collapse;
2. location, freshness, identity, and summary fingerprint construction;
3. one bulk source-listing/delivery-identity lookup and observation write;
4. terminal decisions (`non_india`, `location_unknown`, `no_date`, `stale`,
   `identity_unresolved`, or `unchanged`);
5. scam check, normalization, bounded role-evidence extraction, and schema construction only for
   new/material rows;
6. exact listing/campaign ledger handling, bulk job write, and post-commit identity updates.

Terminal observations and suppression decisions are retained in `source_listings` with bounded
reasons. Raw titles, URLs, companies,
locations, or IDs are never metric labels.

