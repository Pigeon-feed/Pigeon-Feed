# Niche adapter (Unstop / Cutshort / Internshala)

> **Runtime update (2026-09-20):** the historical tick/misfire discussion later in this document
> describes the path this adapter replaced. In production, roots and page continuations are
> durable scan generations claimed by the
> [continuous source dispatcher](continuous-source-dispatcher.md); there is no independent niche
> scheduler burst.

> **Coverage update (2026-09-20):** the durable catalog now follows each provider's own broad
> navigation: Unstop jobs/internships, Internshala's complete jobs/internship taxonomy, and all 18
> official Cutshort broad/tag roots. Narrow residuals remain delivery-disabled controls. Query
> origin is retrieval provenance only; it is never a matcher category. See
> [coverage backbones](coverage-backbones.md).

The **niche** tier is the India-native, fresher/campus-heavy complement to the ATS tier
(differentiation) and the JobSpy tier (Indeed/LinkedIn volume). Three platforms, all HTTP-only —
no browser, no proxy, one shared `curl_cffi` session with Chrome impersonation.

Files: [`src/adapters/niche.py`](../src/adapters/niche.py) (the `SourceAdapter` shell) and
[`src/sources/niche.py`](../src/sources/niche.py) (transport, pagination, per-platform parsing).

| Platform | Transport | Corpus (measured 2026-07-29) | Date source |
|---|---|---|---|
| Unstop | public JSON API (`/api/public/opportunity/search-result`) | ~1,000 jobs + ~770 internships | `approved_date` |
| Cutshort | official webpage JSON (`backend-api/webpage/jobs`) | 18 official broad/tag roots plus delivery-disabled controls | native ObjectId creation clock; `postedDate` retained as refresh only |
| Internshala `/jobs/` | server-rendered HTML, native category taxonomy | provider-owned taxonomy, discovered from navigation | `.detail-row-2` relative date |
| Internshala `/internships/` | same markup, native category taxonomy | provider-owned taxonomy, discovered from navigation | `.detail-row-2` relative date |

All three are India-native, so the `is_india` gate is deliberately **not** applied — their
"Remote" means India-remote and re-filtering would drop real jobs. See
[sources-and-adapters](./sources-and-adapters.md#the-india-gate-global-adapters-only).

---

## Depth, not cadence: why the fetchers walk everything

**Three of the four listings are not ordered by recency, and none accepts a sort parameter.**
This is the single fact that shapes most of the adapter, and it was verified against the live
services:

- Unstop returns the identical page-1 payload for `sort_by=latest`, `sort_by=recent`,
  `sort=latest` and a JSON `filters` sort. Its pages interleave freely — page 5 held rows four
  days older than page 17.
- Internshala's **`/jobs/`** tree ignores `sort`, `sort_by` and `filter`. Sampling `it-jobs` by
  depth found postings from the last 24h spread evenly down the listing (p1: 6, p60: 9, p80: 8,
  p120: 2 of 40 cards) rather than clustered at the front.
- Cutshort's listing has no date field at all, so the question doesn't arise.

The consequence for those three: a **shallow read cannot see a new posting at all** — it is
invisible, not merely late — and polling more often does not help. Depth is the only lever, so
each fetcher walks its listing to exhaustion and lets the `seen_jobs` ledger absorb the repeats.

**Internshala's `/internships/` tree is the exception, and it needs the opposite strategy.**
It *is* recency-ordered, so its first pages already hold everything the 24h delivery gate can
use and depth buys only stale corpus. Measured the same day:

| Tree | page 1 | page 5 | page 10 | page 20 |
|---|---|---|---|---|
| `/jobs/it-jobs` | median age 14d | 21d | 14d | 14d (still going at p120) |
| `/internships/computer-science` | median age **1d** | 6d | 14d | exhausted |

It is also far fresher in absolute terms — 52–76% of its cards were posted within 24h, against
10–12% for the `/jobs/` tree — which is why it is fetched at all. Same markup, same selectors,
so it costs a slug list and a page cap and no new parsing.

`FRESH_MODE` does *not* shorten the walk for this adapter (it does for JobSpy/Naukri, whose
sources *are* recency-ordered). Cutshort no longer has a separate detail-date budget.

Bounds live in config as safety rails, not as coverage tuning:

| Knob | Default | Note |
|---|---|---|
| `NICHE_UNSTOP_MAX_PAGES` | 40 | Unstop reports `last_page` (34 / 26) and stops there; the rail is never normally reached. |
| `NICHE_INTERNSHALA_MAX_PAGES` | 100 | What actually bounds the `/jobs/` walk (no page count is published). |
| `NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES` | 20 | The `/internships/` tree is recency-ordered; this ceiling covers the observed tree and prevents a broken paginator from running forever. |
| `NICHE_CUTSHORT_MAX_PAGES` | 80 | Completeness rail for the official JSON paginator. |
| `NICHE_CUTSHORT_DETAIL_PER_TICK` | 0 | Legacy compatibility only; the official list response now contains the required truth. |

Either page cap set to **0** skips that tree entirely — the supported way to run one without the
other.

Five of Internshala's six `/jobs/` categories end by page 15. `it-jobs` is a broad bucket that
runs past 120 pages (4,800+ postings) whose far tail is stale, so 100 covers every category in
full plus the fresh-bearing part of `it-jobs`. Hitting a rail logs `niche_truncated`
(`status=truncated`, plus a `tree` field, INFO) — expected on every healthy run for `it-jobs`, so
it is a queryable event rather than an alert.

### Adding an Internshala slug

Internshala does **not** 404 an unknown slug — it silently serves a generic all-categories
listing. `testing-internship`, `database-internship` and `it-internship` all read like valid tech
slugs and are exactly that: each returns 50 cards of video editing and graphic design. Before
adding a slug, fetch it and diff the titles against a nonsense-slug control; if they match, it is
a fallback, not a category. `test_no_known_fallback_slugs_are_shipped` guards the three known
traps.

---

## Empty is not unreachable

A listing that answers with zero rows is **healthy**; one that cannot be reached is a **failure**.
Collapsing the two hides an outage behind "no new jobs today", so the two states are kept distinct
end to end — the same split the ATS/Workday fetchers make with `BoardUnreachable`.

- `_get()` returns `None` **only** on transport failure (non-200 or an exception), after one
  retry. It never conflates that with an empty body.
- A failure on **page 1** of every entry point means the source is dead → `SourceUnreachable`.
- A failure on a **later** page keeps everything already collected and logs `niche_page_failed`.
  A transient timeout on page 2 must not masquerade as end-of-data.
- The adapter catches `SourceUnreachable` per source, so one dead platform cannot cost the other
  two their jobs — but if **every** source fails it raises, so `run_source` records `ok=False`
  and the [circuit breaker](./architecture.md#per-source-isolation--the-circuit-breaker) actually
  counts it.

Each source emits `niche_source_complete` (`fetched`/`kept`/`dated`/`undated`/`fetch_ms`) or
`niche_source_failed`, and increments `feed_source_runs_total{source="niche:<platform>"}`. The
sub-source label is bounded (three values) per the
[cardinality law](./observability.md).

---

## Dates

`RawJob.published` is a real datetime or `None`, never a `now()` guess — the delivery freshness
gate (`published_time >= now - MAX_DELIVER_AGE_HOURS`) is only trustworthy if dates are. `_pub`
handles three shapes: Unstop's `GMT+0530` stamp, ISO (naive treated as UTC, not machine-local),
and relative strings via `parse_relative_date`.

**Unstop — `approved_date`, not `updated_at`.** `approved_date` is when the listing went live;
`updated_at` is a last-*modified* stamp that any employer edit bumps. Measured over 300 rows,
`updated_at` ran more than 24h ahead of `approved_date` on 28% of them (worst drift 144 days), so
using it would launder stale postings straight through the freshness gate. `approved_date` is not
ISO — it is `2026-07-29 00:38:24 GMT+0530` — which a bare `fromisoformat` rejects, hence the
dedicated pattern in `_pub`. `posting_date` is present in the schema but empty in practice.
Result: **100% of Unstop rows carry a real date.**

**Cutshort — two source clocks from official JSON.** The official webpage JSON supplies a native
24-hex job id, `jobFactSummary.postedDate`, and `sanitizedComment`. The ObjectId timestamp becomes
`source_created_at` and is the only freshness/delivery clock; `postedDate` becomes
`source_refreshed_at` for audit. An employer refresh therefore cannot launder an old opening into
the 24-hour delivery window. Duties arrive in the same response, so routine detail GETs are zero.

**Internshala — the row that carries it.** The relative date is read from `.detail-row-2` and
matched at the front of that element's own text. Reading it from the whole card would let the
regex match a date phrase inside the job description ("…launched 2 weeks ago…"). The row trails
badges (`"3 weeks agoBe an early applicant"`), so only the leading date is taken. **~98% of rows
carry a date;** the remainder genuinely show none.

---

## Per-source field parsing

**Unstop.** `title`, `organisation.name`, `jobDetail.locations` (or `"Remote"` when
`jobDetail.type == "wfh"`), `seo_url`. Experience: internships and any `fresher`/`student`
eligibility filter → `Entry-level`, else `jobDetail.min_experience` → `"N+ years"`.

**Cutshort.** `_cutshort_page` calls the official JSON endpoint for each skill slug and page, with
a deterministic hourly cache slot. `_cutshort_row` preserves native identity, both clocks, duties,
and query provenance. Pagination advances while the API returns a full useful slate, bounded by
`NICHE_CUTSHORT_MAX_PAGES`; a job found through several skills still collapses by URL.

`fetch_cutshort_catalog()` reads the provider's official pageable job-category/tag index. A new
catalog is adopted only after every page is valid and the traversal terminates normally; a partial
response cannot retire known roots. The resulting fingerprint participates in the same atomic
last-known-good provider reconciliation as the other durable query catalogs.

**Internshala.** Every field gets its **own** `select_one`. This matters more than it looks: a
comma-separated selector list returns the first element in *document order* matching any branch —
not the first branch that matches — so a list like `".company-name, .company"` resolves to the
outer `.company` container and yields the title glued onto the company name. The verified
selectors are:

| Field | Selector |
|---|---|
| title | `.job-internship-name` |
| company | `.company-name` |
| location | `.row-1-item.locations` |
| posted | `.detail-row-2` (leading relative date) |
| experience | the `.row-1-item` carrying `.ic-16-briefcase` |
| skills | `.job_skills .job_skill` |
| url | `a.job-title-href`, absolutised |

`"No experience required"` is Internshala's fresher marker and maps to `Entry-level`. That rule
now lives in `normalize_experience`'s `_ENTRY_RE`, not in the card parser, so the same phrasing
from any other source gets the same treatment. A card with no usable title/URL is skipped — it
costs itself, not the page.

**The `/internships/` tree renders no experience chip at all** — the briefcase `.row-1-item` is
simply absent — so `_internshala_card` pins `Entry-level` and `job_type="Internship"` from the
URL tree instead. This is not cosmetic: a null experience is scored *neutral* by the bot for
every user, so an unpaid internship would reach an eight-year engineer at the same weight as a
fresher. The tree the card came from is the only experience signal available, so it is used.

---

## Classification: earned, not asserted

`NicheAdapter.source_scoped = False`, and every job carries its platform's own skill /
work-function text in `RawJob.extra`.

`source_scoped=True` tells `classify_category` *"this source is already tech-filtered, keep
anything you can't place"*. That is a fair claim for Internshala's category slugs and Cutshort's
skill pages, but not for Unstop: its API exposes no category filter at all (`category=`,
`specialization=` and `course=` are silently ignored — the row count never changes) and the
fetcher applies none, so the whole platform arrives unfiltered. Asserted trust therefore relabels
every title the non-tech regex happens to miss as "software engineering and development".

Feeding `extra` instead lets the classifier judge each job on real signal. Measured on live data:

| | asserted trust | un-scoped, no `extra` | **un-scoped + `extra`** |
|---|---|---|---|
| unstop (180) | 79 | 21 | **30** |
| cutshort (100) | 100 | 97 | **97** |
| internshala (100) | 72 | 48 | **50** |

`extra` is what recovers the real tech that a bare un-scope would lose (robotics,
application-development, data-governance roles), while sales/telecalling/personal-assistant roles
drop on their own merits. The tech-scoped platforms barely move, which is the expected shape.

`extra` also decides **which** bucket a job lands in, not just whether it is kept. It did not
originally: the bucket rules ran over the title alone, so a vague title — which is most of what a
fresher-focused source carries — fell to the software-engineering default regardless of what the
source said the role was. The rules now run a second pass over `extra`, so `"Associate"` with
data-science skills is filed under data science and `"Trainee"` with QA skills under QA. That
pass sits **after** the non-tech drop on purpose: Unstop's `extra` is a candidate-facing blob and
a sales role there really does list `"C, C++, JAVA, PYTHON"`, so the work-function keeps its veto.

Two vocabulary gaps were closed at the same time, both of which sent jobs to the wrong place:

- **Silicon and robotics were dropped, not kept.** Nothing in the rules knew `vlsi`, `verilog`,
  `rtl`, `fpga` or `semiconductor`, so `"VLSI Design Intern"` matched no bucket, no non-tech
  pattern and no broad signal, and fell to the (default-off) LLM branch — i.e. it was discarded.
  This section previously claimed `extra` already rescued VLSI; it did not until that vocabulary
  existed. (`"Physical Design Engineer"` still drops — `NON_TECH_RE` lists `"design engineer"` to
  catch mechanical roles. Documented in the tests as a known boundary.)
- **Campus "engineer" titles were kept as software regardless of discipline.** `"Graduate Engineer
  Trainee"` carries no domain word, so `BROAD_TECH_RE` saw the bare `"engineer"` and defaulted it
  to software. Mechanical/civil CAD tooling (`autocad`, `solidworks`, `catia`, `ansys`) is now
  non-tech vocabulary, so the same title splits on its skills: AutoCAD drops, Spring Boot stays.

---

## Scheduling

The adapter does **not** walk the listings. It drains a bounded slice of a durable SQLite
queue every couple of minutes, which is what turns the same coverage from a burst into a
trickle. Two tables in the board-registry database
([`src/registry/listings.py`](../src/registry/listings.py)):

- **`listing_targets`** — one row per unit of work (a listing page, a skill slug). `next_poll_at`
  is the schedule, so a dropped scheduler tick costs nothing; the target is simply picked up by
  the next one.
- **`seen_listings`** — one row per job URL already processed, keyed on `md5(url)`, the same id
  the pipeline writes as Mongo's `_id`.

Both are deliberately source-agnostic: an aggregator always has the same shape (some fetch
returns a set of job URLs, most already known), so JobSpy — where a target is one
term × location query — and the headed-browser sources fit without a schema change.

### Why this replaced the 2-hour walk

| | before | after |
|---|---|---|
| shape | ~400 requests in a ~4-min burst, 12×/day | ~2.8 requests/minute, continuous |
| CPU per sweep | 86 s of HTML parsing | ~2 s + full parse of new rows only |
| Atlas writes | ~35k/sweep, nearly all no-ops | new listings only |
| peak RAM | whole corpus held in one list | a few hundred rows per tick |
| a dropped tick | loses that 2h window entirely | costs nothing |

The CPU figure is the load-bearing one. Measured on a real 50-card Internshala page: full field
extraction 115.6 ms, URL-only extraction 3.1 ms. Checking the cache **between** those two steps
is the whole optimization, so a page whose listings are all known costs ~3% of what it used to.
The Atlas figure follows from `add_jobs` upserting with `$setOnInsert` — re-ingesting a known
job was always a write that changed nothing.

Verified live: two consecutive ticks over the *same* pages read 260 rows each; the first found
237 new, the second found 3, and wall-clock fell from 7.5 s to 2.3 s.

### Pace queues

A target's cadence is **earned**, not configured:

| Tier | Interval | Visits/day |
|---|---|---|
| hot | 1h | 24 |
| fast | 2h | 12 |
| medium | 4h | 6 |
| slow | 8h | 3 |
| floor | 24h | 1 |

Produced something → one step faster. Produced nothing → one step slower. The hysteresis stops
a single quiet visit from crashing a good page to the floor.

**The floor is a hard rule**: every page is fetched at least once a day whatever its history.
That is a product requirement, and it doubles as the backstop under the seen-cache — even a
wedged cache cannot hide a page for more than 24 hours.

**Each target also carries its own floor**, and this is the subtle part. "New rows per visit" is
the obvious signal and it is actively wrong for an unordered listing: new jobs land on a random
page, so visiting more often mechanically lowers new-rows-per-visit, which demotes the page,
which is the opposite of what freshness wants — the loop fights itself. So ordering is recorded
per source:

- **Unordered** (Unstop, Internshala `/jobs/`, Cutshort) — seeded `floor_tier="fast"` and never
  decay past 2h. Every page must keep sweeping. That is simply what an unsorted index costs.
- **Recency-ordered** (Internshala `/internships/`) — page 1 earns `hot`; deep pages are allowed
  to fall to the 24h floor because they genuinely have nothing to offer.

Steady state is roughly **4,000 fetches/day**, against a configured capacity of 5,760
(`NICHE_MAX_TARGETS_PER_TICK` × ticks/day).

### Depth is discovered, not configured

Seeding creates page 1 of each slug. A full slate creates page N+1; an empty page deactivates
itself, and is re-activated automatically if the page before it comes back full. So the queue
tracks each listing's real shape in both directions — which matters, because those shapes are
nothing alike: five Internshala job categories end by page ~12 while `it-jobs` runs past 160.
`NICHE_*_MAX_PAGES` are rails on that discovery, not coverage settings.

### Cutshort migration

The old HTML path held Cutshort rows in `seen_listings` until a second request found a date. The
official JSON path makes those continuation rows obsolete. On the first new run,
`discard_unresolved_source("cutshort")` removes only unresolved legacy rows so the same openings
can be rediscovered with native identity and trustworthy clocks. Resolved seen rows remain intact.

### Native taxonomy lifecycle

Internshala seeds are the union of the provider's native jobs and internships navigation trees
plus the previous validated roots during migration. Cutshort uses its complete 18-root official
index. This is a retrieval contract, not an occupation ontology: discovered slugs decide where the
source is read, while the job's own title and bounded evidence decide who may receive it. Narrow
residual queries stay in the catalog as delivery-disabled controls until the coverage comparator
proves unique, fresh supply that the broad roots missed.

**Misfire tolerance matters here in a way it does not for ATS/Workday.** APScheduler's default
`misfire_grace_time` is one second, so a run that cannot be dispatched immediately — the blocking
pool has only 3 workers, shared with ats/workday (30 min), delivery (15 min) and the embed sweep
(3 min) — is dropped rather than deferred. For the registry-backed sources that is harmless: their
tick is only a *"who is due?"* pump and `next_poll_at` in SQLite is the durable schedule, so due
boards simply roll to the next tick and nothing is lost. Niche has **no per-item poll state** —
the tick *is* the fetch — so a dropped tick silently loses that entire 2h window with no catch-up.

`orchestrator.misfire_grace_seconds(spec)` therefore gives every source a grace of one full
cadence (`SOURCE_MISFIRE_GRACE_CYCLES`, default 1.0), with `coalesce=True` so a backlog collapses
into a single run instead of stampeding the pool on resume: **start late if we must, never skip.**

---

## Design decisions & rationale

- **Depth over cadence.** Because no listing is recency-ordered, polling frequency buys nothing
  and depth buys everything. This inverts the usual instinct and is the reason `FRESH_MODE` does
  not shorten these walks.
- **Empty vs unreachable, kept distinct end to end.** A health verdict that cannot tell "no jobs"
  from "no answer" is worse than none — it converts an outage into silence. The adapter records
  typed target failures and exposes a degraded run without pausing healthy sibling providers.
- **Immutable creation beats promotion time.** Cutshort exposes both. Delivery uses the ObjectId
  creation clock, while the mutable `postedDate` is retained only for audit. That rule prevents a
  promoted old opening from becoming fresh again without adding another request.
- **Trust earned per job, not asserted per batch.** `source_scoped` is a blunt batch-level
  instrument. Populating `extra` moves the decision to where the evidence is, and costs almost
  nothing on the platforms that really are tech-scoped.
- **One `select_one` per field.** The document-order semantics of a comma-separated selector list
  are a genuine footgun; keeping one selector per field is worth the extra lines. When adding a
  field, verify it against a live page rather than assuming the fallback chain works.
- **Real-date-or-`None`.** Inherited from the adapter contract and load-bearing here, since two of
  three platforms need non-obvious work to produce a trustworthy date at all.
