# Bounded discovery and mandatory detail work

> **Status (2026-09-20):** implemented for ATS, Workday, LinkedIn, and Cutshort. Mandatory ATS,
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
  retry, terminal states, and counters.
- [`sources/ats.py`](../src/sources/ats.py): cheap Greenhouse, SmartRecruiters and Workable list
  rows plus `fetch_ats_detail()`.
- [`adapters/ats.py`](../src/adapters/ats.py): free gates, durable debt creation, and the temporary
  bounded compatibility drain.
- [`sources/workday.py`](../src/sources/workday.py) and
  [`adapters/workday.py`](../src/adapters/workday.py): list/detail split with the final Workday
  `startDate`, locations and duties accepted only from the detail response.
- [`adapters/detail.py`](../src/adapters/detail.py): exactly one claimed ATS, Workday, or LinkedIn
  detail debt; success flows to the single writer, while retry/permanent/freshness outcomes settle
  only that item.

`detail_work` is keyed by provider + stable source listing identity + a content fingerprint. A
completed unchanged listing is therefore not fetched again, while a real revision creates a new
unit. Claims have leases, so a process death makes work reclaimable. A failure affects only its
own row; retries back off and stop after six attempts. Terminal states are `complete`,
`complete_empty`, `permanent_failure`, and `freshness_expired`.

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

Greenhouse, SmartRecruiters, Workable, and Workday create durable detail units only after the
cheap list facts pass. Lever and Ashby already carry usable duties in their list response, so they
do not need this second request. Workday's relative list label is only an early rejection hint;
the final stored publication time is the detail response's `startDate`.

## Response-memory rules

Buffered JSON/HTML responses have a hard 32 MiB ceiling in
[`sources/http_limits.py`](../src/sources/http_limits.py). Lever paginates at 250 rows.
Ashby's unpageable top-level `jobs` array is decoded incrementally by
`_stream_json_array_with_etag()` in [`sources/ats.py`](../src/sources/ats.py); only the current raw
object is buffered, and a single object over 32 MiB fails explicitly as `response_too_large`.

These are memory-safety rails, not job-count limiters. Every valid item in every reachable page is
still eligible to flow onward.
