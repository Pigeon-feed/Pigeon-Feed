# Bounded discovery and mandatory detail work

> **Status (2026-09-24):** implemented for ATS, Workday, LinkedIn, and Cutshort. Mandatory ATS,
> Workday, and LinkedIn details are now independent units in the
> [continuous dispatcher](continuous-source-dispatcher.md). The adapters retain a bounded drain
> only for the explicit dispatcher-off/manual compatibility path.

Some providers expose enough truth in their list endpoint. Others require one job-detail request
before a `RawJob` is safe to ingest. Doing every detail request inline made a large board block its
fetch thread, made one bad posting hold the rest of the board, and repeated work after restarts.

The implemented flow is:

```text
bounded list page
  -> cheap identity, India and preliminary freshness checks
  -> durable SQLite detail_work row (content-keyed, idempotent)
  -> bounded claim with a lease
  -> one independent detail request
  -> complete RawJob OR retry_wait OR an explicit terminal state
```

The code boundaries are:

- [`registry/detail_work.py`](../src/registry/detail_work.py): enqueue, lease/reclaim, exponential
  freshness-bounded retry, explicit terminal states, flow sampling, and counters.
- [`sources/ats.py`](../src/sources/ats.py): cheap Greenhouse, SmartRecruiters, Workable and
  Breezy list rows plus `fetch_ats_detail()`.
- [`adapters/ats.py`](../src/adapters/ats.py): free gates, durable debt creation, and the temporary
  bounded compatibility drain.
- [`sources/workday.py`](../src/sources/workday.py) and
  [`adapters/workday.py`](../src/adapters/workday.py): list/detail split with the final Workday
  `startDate`, locations and duties accepted only from the detail response.
- [`adapters/detail.py`](../src/adapters/detail.py): exactly one claimed ATS, Workday, or LinkedIn
  detail debt; success flows to the single writer, while route retry, posting-gone, schema,
  ingestion, and freshness outcomes affect only that item.

`detail_work` is keyed by provider + stable source listing identity + a content fingerprint. A
completed unchanged listing is therefore not fetched again, while a real revision creates a new
unit. Claims have leases, so a process death makes work reclaimable. A failure affects only its
own row. A timeout, connection failure, 403, or 429 remains recoverable beyond six attempts and
backs off only until the posting's real `deliverable_until` boundary. LinkedIn completion is
explicitly `complete_with_experience` or `complete_checked_unstated`; an HTTP 200 with a usable
description but no numeric requirement is a successful check, not a fetch failure. HTTP 404/410
settles as `posting_gone`; crossing the useful boundary settles as `freshness_expired`.

Claims normally serve seven fresh never-attempted debts for each old/retry debt. This prevents an
outage backlog from consuming new jobs' useful lifetime without starving durable recovery. At 20
minutes an item becomes visibly late and raises a throttled admin alert, but is still never sent
without the required check. A downstream Mongo/pipeline failure returns the fetched work to
`retry_wait`; settlement happens only after ingestion, so crash replay remains idempotent.

The Mongo `source_listings` ledger is checked once for the whole retained list batch before detail
debt is written. That durable check survives loss of the local SQLite volume. It also advances
only `last_observed_at` for an exact repeat; it does not advance `last_processed_at`, a delivery
clock, or a campaign clock. Title, location, job type, work mode, original source clock and target
URL changes are material for ATS details. Workday deliberately excludes its moving
`Posted N Days Ago` label from the detail fingerprint; the detail response's `startDate` is the
authoritative clock.

## Source-specific rules

### Cutshort

Cutshort no longer uses an HTML skill page plus a per-job date request. The source reads the
official JSON endpoint in [`sources/niche.py`](../src/sources/niche.py). Each row already contains:

- the native 24-hex job id, whose ObjectId timestamp is the immutable creation clock;
- `jobFactSummary.postedDate`, retained as the refresh clock for audit only;
- `sanitizedComment`, used as bounded occupational evidence.

Freshness and delivery use `source_created_at`, never `source_refreshed_at`. This prevents an edit
or promotion from making an old opening look new. Obsolete unresolved HTML-era Cutshort rows are
discarded by [`registry/listings.py`](../src/registry/listings.py); routine Cutshort detail budget
is now zero.

### ATS and Workday

Greenhouse, SmartRecruiters, Workable, Breezy, Oracle, iCIMS, Taleo, and Workday create durable detail units only after
the cheap list facts pass. Breezy uses its stable public job page because its list JSON normally
contains no duties. Lever and Ashby already carry usable duties in their list response, while
Keka, Zoho Recruit, and greytHR now map the description fields already present in their list
payloads; none of those sources buys a second request. Workday's relative list label is only an
early rejection hint; the final stored publication time is the detail response's `startDate`.

The complete scheduled-platform contract lives in
[`sources/description_capabilities.py`](../src/sources/description_capabilities.py): every one of
the 23 platforms is explicitly `inline`, `selective_detail`, or `title_only`. An unknown platform
has no permissive default. Zappyhire is the one declared title-only source and persists the bounded
reason `source_has_no_description_endpoint`.

Large listing chains are durable too. [`registry/board_scans.py`](../src/registry/board_scans.py)
owns one page at a time for Workday, Lever, SmartRecruiters, Oracle, iCIMS, and Taleo. Each successful page commits its
accepted rows and creates exactly one next offset; a restart resumes that offset rather than
re-reading page one. The board's ETag, counts, and complete snapshot are updated only after the
terminal page. A failed or expired page makes the generation incomplete and cannot publish a
partial snapshot as complete. This is a scheduling boundary, not a depth cap: a 4,056-row Lever
board is 17 normal 250-row units, and a 534-row SmartRecruiters board is six 100-row-or-smaller
units.

`deliverable_until` travels with every detail debt. An indexed integer projection lets the
dispatcher expire known deadlines before proxy selection or rate admission; the authoritative ISO
value remains in the payload and is also checked before HTTP and when a retry is scheduled. Work
that cannot finish inside its delivery window becomes `freshness_expired` without buying another
request. A missing/invalid boundary remains unknown and is not silently expired.

### LinkedIn

LinkedIn search rows cross the same cheap boundary before a paid phone detail request. The adapter
first applies central freshness and India eligibility, resolves the native listing identity, and
then performs one bulk Mongo novelty check for the retained page. Explicitly foreign, stale,
unknown-location, identity-unresolved, and unchanged listings do not buy a detail request. They
still follow the common ingestion/rejection path where required so their bounded rejection reason
remains observable.

An eligible detail unit carries the search row's `deliverable_until` deadline. The detail adapter
checks it immediately before phone HTTP; older legacy queue rows derive the same boundary from
their stored source clock and expire closed when it cannot be proven. The content fingerprint
includes title, location, work mode, job type, source clock, and target URL, so a material listing
revision can create new work while an unchanged listing remains suppressed.

Each successful LinkedIn search page records how many new detail debts it created, including a
zero-debt page. The dispatcher uses the rolling debts/page ratio, recent completions, oldest debt,
and currently healthy phone count to reserve approximately one LinkedIn search start for every
`k` detail starts. A small LinkedIn-search floor and a separate Naukri share remain protected.
Open phone/platform circuits are checked before a detail row is claimed, so one route outage does
not burn an attempt on every queued job.

## Response-memory rules

The dispatcher has a cumulative 32 MiB decoded-data budget. An ordinary buffered response has a
separate hard **8 MiB** ceiling in
[`sources/http_limits.py`](../src/sources/http_limits.py). Actual chunks are charged while read,
across every hidden continuation request in the same unit; admission estimates are not treated as
a memory guarantee. Lever starts at 250 rows and retries the same cursor at a smaller page size if
that body reaches the ceiling.
Ashby's unpageable top-level `jobs` array is decoded incrementally by
`_stream_json_array_with_etag()` in [`sources/ats.py`](../src/sources/ats.py); foreign rows are
discarded while their current object is in memory. One posting may occupy at most 2 MiB and becomes
a visible `posting_too_large` partial outcome beyond that boundary. The stream charges its unit only
for what stays in memory: the peak working buffer plus each retained row's raw size. The unit's
limit is `DISPATCH_ASHBY_DECODED_BYTES` (8 MiB). Retained rows beyond it end the read as a visible
`response_too_large` partial that keeps the rows already accepted. A partial chain preserves its
accepted rows but cannot advance the board ETag or complete-snapshot fingerprint.

Descriptions that necessarily arrive with a list row are retained as bounded raw evidence, but
experience extraction, role-evidence parsing, content hashing and full schema construction occur
only after the bulk source-listing decision says `new` or `material_revision`. An unchanged open
listing therefore costs one bulk observation update and no semantic parsing.

Role evidence uses deterministic `role-evidence/v3`. Raw input is capped at 8,000 characters,
HTML entities are decoded to stability, markup is parsed rather than regex-stripped, executable
content is removed, and exact lines are de-duplicated in order. Explicit responsibilities/duties
sections win. Without a section, only candidate-directed or imperative duty sentences survive;
generic employer, compensation, accommodation, qualification, and benefits prose cannot become
matching evidence. Output remains capped at 1,600 characters. The bounded
`feed_role_evidence_outcomes_total{platform,status,route}` metric exposes available, pending, and
unavailable results without job-level label cardinality.

Internshala skill chips, Cutshort `allSkills`, and Unstop `required_skills` are deliberately not
role evidence. Internshala `.about_job`, Cutshort `sanitizedComment`, and Unstop description/detail
text are the corresponding genuine-duty inputs. `RawJob.extra` remains part of the general source
contract, but these UI skill tags no longer populate it.

These are memory-safety rails, not job-count limiters. Every valid item in every reachable page is
still eligible to flow onward.
