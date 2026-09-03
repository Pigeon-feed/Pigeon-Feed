# Sources & adapters

Every job enters the feed through an **adapter**. Adapters are **fetch-only**: they pull jobs
from a platform and return `[RawJob]`. They never touch the DB, never classify/dedup, and never
push to the bot — all of that is the [pipeline](./pipeline-and-filtering.md)'s job. This is what
makes sources swappable: turning one off can't affect the others.

Two layers:

- [`src/adapters/*`](../src/adapters/) — the contract-facing layer. Each defines a class
  implementing the `SourceAdapter` Protocol, maps raw source data into `RawJob`s, applies the
  India + tech filter for global sources, and (for ATS/Workday) owns the fetch-pool concurrency
  and registry bookkeeping.
- [`src/sources/*`](../src/sources/) — the per-source transport layer: the actual HTTP/browser
  code, per-platform JSON/HTML parsing, date helpers, and session builders. Returns plain dicts
  (a DataFrame for JobSpy). This is where the substantive network logic lives; `adapters/` is the
  normalization/orchestration shell on top.

---

## The contract (`SourceAdapter` / `RawJob`)

[`src/adapters/base.py`](../src/adapters/base.py) defines both.

`RawJob` (a dataclass): required `title`, `url`; optional `company`, `location` (default
`"India"`), `job_type`, `published` (real `datetime` **or `None`**), `experience`, `source`
(job domain), `source_tag` (provenance, e.g. `ats:greenhouse`), `extra` (description/dept text
to strengthen classification).

`SourceAdapter` (a `@runtime_checkable` Protocol): attributes `name`, `needs_enrichment`
(False = structured → lands `processed`; True = RSS → lands `pending`), `source_scoped` (True
when the source already scoped to tech), and the single method `fetch() -> List[RawJob]`.

**Dates are the adapter's responsibility.** Each source has its own date format, so each adapter
normalizes to a real `datetime` or `None` — **never a `now()` guess**. A fake `now()` would
poison the freshness gate (a months-old job would look brand-new and get pushed). This is a hard
guardrail.

The orchestrator ([`src/orchestrator.py`](../src/orchestrator.py)) holds the `SOURCES` registry
(name, factory, cadence, enable-flag, deliver-flag) and runs each enabled adapter through
`pipeline.ingest` in isolation. See [architecture](./architecture.md).

---

## The India gate (global adapters only)

The three **global** adapters — ATS, Workday and Oracle — apply `is_india(loc)` (from
[`categorize.py`](../src/pipeline/categorize.py)) **at job level inside `_fetch_board`**, along
with `classify_category(title)`:

```python
if not url or not title or url in seen or not is_india(loc) or classify_category(title) is None:
    continue
```

The four **India-native** adapters (JobSpy-India, Naukri, Niche, Wellfound) do **not** apply it —
their "Remote" means India-remote, and re-filtering would drop real India jobs. `is_india` uses
word-boundary matching over India/Bharat keywords, 150+ cities, all 28 states + 8 UTs, IT
neighborhoods/tech-parks, and global-remote patterns.

> **Airport-code bug family.** Bare 2–3 letter airport codes (`blr`, `hyd`, `del`, `amd`, …)
> were **removed** from the city regex: as `\b`-bounded tokens they false-matched foreign
> strings ("Del Mar, CA", "Del Rio, TX", "AMD", "Boulogne-sur-Mer"). ATS location fields use
> full city names, so the recall cost is ~nil and the gate stays precise. Do not re-add them.
>
> The same family is why iCIMS is safe to read. Its location format is `CC-Region-City`, so an
> India row reads `IN-Karnataka-Bengaluru` — but so does `US-IN-Indianapolis`, where `IN` is
> Indiana. The gate rejects the second and accepts the first, because it matches on city and
> state NAMES, never on the two-letter code. Verified explicitly when iCIMS was added.

**Server-side India scoping.** Three platforms let the API do the geo filter before it sends
rows, which is strictly better than fetching the world and discarding it: SmartRecruiters
(`ATS_SR_COUNTRY=in`), SuccessFactors (`ATS_SF_LOCATION=India`) and Oracle
(`ORACLE_SCOPE_LOCATION`). In every case the client-side `is_india` gate **still runs** — the
server scope is an optimisation, not a guarantee, and a tenant with the facet disabled must not
silently ship the whole world.

---

## Adding a platform: which shape does it need?

**Almost never a new adapter.** Fifteen platforms share one. An adapter exists per
**scheduling + identity shape**, not per vendor, so the only question a new platform asks is:
*what addresses one unit of work, and what schedules it?*

| What addresses one unit of work | Where it goes | What you write |
|---|---|---|
| ONE slug on a known URL template (`{slug}.vendor.com`, `vendor.com/{slug}`) | a **fetcher** in [`sources/ats.py`](../src/sources/ats.py) | `fetch_x(slug, etag=None)` + three map entries |
| A multi-part tenant coordinate (host + tenant + site, host + site number) | its **own registry kind** | a table, an adapter, a `SOURCES` entry, two flags |
| A global listing you page through, not a per-company board | a row in `listing_targets` | a fetcher + seed specs; no schema change |

### The slug-shaped checklist (the cheap path)

1. `fetch_x(slug, etag=None) -> (company, [rows], etag) | None` in `src/sources/ats.py`.
   Returning **`None` is a health verdict, not "no jobs"** — it drives the failure backoff and
   deactivates the board on the 8th consecutive one. An alive board with nothing open returns
   `(name, [], etag)`.
2. Register the code in **`FETCHERS`, `ATS_NAME` and `ATS_SOURCE`** — all three. A code in one
   map and not another labels every metric `?`, which is invisible until someone reads a
   dashboard. (`ATS_DATELESS` too, if the platform publishes no posting date.)
3. Dates through `_epoch_or_iso` (or a format-specific parser); **never `now()`**.
4. URLs through `_uniq_url` — job `_id` is `md5(url)`, so a board-unique fallback collapses a
   whole company to one posting.
5. Paginate, bounded by `ATS_MAX_PAGES_PER_BOARD`, and log `status=truncated` when the cap is
   what stopped you.
6. Discovery: a `BOARD_URL` template and a **fail-closed** liveness predicate in
   [`tools/ats_prober.py`](../tools/ats_prober.py), plus host patterns in `cc_duckdb_import.py`,
   `wayback_import.py` and `mention_harvest.py`. Pin the predicate against known-real AND
   known-fake slugs before shipping it — a phantom board burns a poll slot forever.
7. `_ATS_TOKENS` in [`pipeline/quality.py`](../src/pipeline/quality.py) and `ATS_CODE_KEY` in
   `grafana/_dashboard_lib.py`.
8. Tests in `tests/unit/sources/` covering URL collapse, truncation, the empty-vs-dead verdict,
   and the date.

Nothing in `orchestrator.py`, `config.py`, `config_report.py` or the registry schema. **A new
ATS platform needs no switch of its own**: it is enabled by having boards in the catalog, which
is why the code can ship inert and be turned on by running discovery for it.

### The board-kind checklist (Workday / Oracle shape)

Everything above, plus: a DDL block and `ORACLE_TABLE`-style constant in
[`registry/db.py`](../src/registry/db.py); `_TABLES` / `_IDENTITY` / `_mongo_to_row` entries in
[`registry/boards.py`](../src/registry/boards.py); an adapter in `src/adapters/`; a `SourceSpec`
in `orchestrator.py` with a **unique `offset_seconds`**; `*_ENABLED` / `*_DELIVER` in
`config.py` **and** `config_report.py` (a test fails if you forget the second); the
bootstrap/reconcile calls in `main.py`; and the kind in `metrics._refresh_registry_gauges_locked`.

---

## Per-platform handling

| Adapter | `name` | Transport | `source_scoped` | India gate |
|---|---|---|---|---|
| ATS (15 platforms: 6 global + 4 India-native + iCIMS/Trakstar/SuccessFactors/HireBridge/Taleo) | `ats` | urllib JSON/HTML APIs, plus curl_cffi for iCIMS/HireBridge/Taleo | False | yes (job-level) |
| Workday | `workday` | curl_cffi JSON (`wday/cxs`) | False | yes (job-level) |
| Oracle Recruiting Cloud | `oracle` | urllib JSON (`hcmRestApi`) | False | yes (job-level) |
| JobSpy (Indeed/Naukri) | `jobspy` | `jobspy` library (DataFrame) | False | no (India-native) |
| LinkedIn | `jobspy` (same queue) | **our own guest-API client** | False | no (India-native) |
| Naukri | `naukri` | headed stealth browser | True | no |
| Niche (Unstop/Cutshort/Internshala) | `niche` | curl_cffi JSON/HTML | False (per-job `extra`) | no |
| Wellfound | `wellfound` | headed stealth browser | True | no |

All of them declare `needs_enrichment = False` — they run the **structured full gauntlet**. (The
RSS path, which uses `needs_enrichment=True` and lands `pending` for the enrichment worker, is a
separate discoverer — see [architecture](./architecture.md#the-rss--enrichment-path).)

### ATS ([`adapters/ats.py`](../src/adapters/ats.py) + [`sources/ats.py`](../src/sources/ats.py))

Covers Greenhouse (`gh`), Lever (`lv`), Ashby (`as`), SmartRecruiters (`sr`), Workable (`wk`),
Breezy (`bz`) — the 6 global — plus the 4 India-native ATS Keka (`ke`), Zoho Recruit (`zr`),
greytHR (`gt`), Zappyhire (`zp`), plus iCIMS (`ic`), Trakstar Hire (`tk`), SuccessFactors
(`sf`), HireBridge (`hb`) and Taleo (`tl`) (their own section below). Boards come from the SQLite registry
(`get_due_boards("ats", limit=ATS_MAX_BOARDS_PER_RUN)`); the `code:slug` board id selects the
fetcher. Fetch is a `ThreadPoolExecutor(ATS_FETCH_WORKERS=32)`, one board per thread, wrapped in
`in_current_context` so raw pool threads keep the `run_id`; results are written back to the
registry in **one batched transaction**.

- **Dates:** `_epoch_or_iso` (epoch-ms or ISO) → real datetime or `None`; Zappyhire reads an
  epoch-ms sort key. Fetchers **never fake `now()`**. Zoho's `Date_Opened` is a bare `d/m/Y`
  with no locale marker and the tenant locale genuinely varies, so `_zoho_date_order` scans the
  whole board for one *unambiguous* date (a part >12 can only be the day) and lets it pin the
  format for every row — falling back to DD/MM only if the board is entirely ambiguous. Guessing
  per-row mis-dates by up to ~11 months whenever both parts are ≤12, and a fresh job read as
  stale is dropped by the freshness gate — the same failure mode as the Ashby `publishedAt` bug.
- **Greenhouse enabled-JD experience parse:** Greenhouse is fetched with `?content=true` and the
  JD HTML is run through `extract_experience_from_jd` (Lever/Ashby/Workable/Breezy do the same
  with their description fields).
- **ETag / 304 conditional GET** where supported (Greenhouse, Lever, Ashby, SmartRecruiters,
  Breezy): sends `If-None-Match`, and on 304 returns empty with the same etag so the registry
  just advances `next_poll_at` without re-classifying. Workable/Keka/Zoho/greytHR/Zappyhire have
  no ETag support (always full fetch).
- **SmartRecruiters N+1 avoidance:** a per-posting detail GET is spent **only** when the
  structured `experienceLevel` didn't resolve **and** the posting passes India **and** tech —
  paced serially with jitter (`0.2–0.6s`), and bounded by `ATS_SR_MAX_DETAIL_FETCHES=40` per
  board. This avoids a detail GET for every posting (incl. non-India/non-tech) and the
  IP-throttle that would follow.
- **Per-board pagination (`ATS_MAX_PAGES_PER_BOARD=30`).** A fetcher must never return only the
  API's first page. SmartRecruiters caps at 100/response and Zappyhire at 50; both now loop on
  `offset`/`page` until a short page, no new ids, the declared total, or the cap — and log
  `status=truncated` if the cap is what stopped them. This was a live 85% supply loss: 62 of 97
  India SmartRecruiters boards were truncated, and paginating with the server-side
  `&country=in` scope (`ATS_SR_COUNTRY`) took India+tech postings from **577 → 3,623 (6.3×)**.
  Some boards were contributing *nothing* — `aecom2` went 0 → 102, because its first 100 global
  postings happened to contain no India rows at all.
- **URL uniqueness is load-bearing (`_uniq_url`).** Job `_id` is `md5(url)`, so a fallback URL
  that is merely *board*-unique (a bare careers page, or a template with a missing id rendered
  as the literal `"None"`) makes every posting on the board hash to the same `_id` — dedup keeps
  one, `$setOnInsert` no-ops the rest, and the whole company collapses to a single job. Fetchers
  return `""` when no per-job id exists; the adapter skips falsy URLs, so the cost is one
  posting instead of one board.

### iCIMS (`ic`), Trakstar (`tk`), SuccessFactors (`sf`), HireBridge (`hb`), Taleo (`tl`)

Three slug-shaped platforms that joined the ATS fetcher set. They share one property that
shapes all three: **none of them puts a posting date on its listing.**

**iCIMS.** Two-step. The listing card (`iCIMS_JobCardItem`) carries title, location and a stable
`/jobs/{id}/{slug}/job` URL and no date — the card's optional fields are tenant-configured, and
one live tenant exposes ID and Category only, with no date column even in its sort menu. The job
page carries a full JSON-LD `JobPosting`: `datePosted`, a structured `jobLocation`, and the
description. So a detail GET is spent **only** on rows that already pass India + tech
(`ATS_ICIMS_MAX_DETAIL_FETCHES`), the SmartRecruiters N+1 rule for the same reason.

**Server-side India scope** (`ATS_ICIMS_LOCATION`, via `searchLocation`). iCIMS boards are
overwhelmingly US, so unscoped a large board burns its whole page budget on rows the gate will
reject — and any India roles past the cap are never seen at all. Verified live: one tenant went
20 rows → 3, all Indian. When the scoped listing comes back empty the fetcher logs
`status=scoped_empty`, because "no India roles here" and "the filter did not work on this
tenant" are otherwise the same zero.

> **Transport: curl_cffi, not urllib.** iCIMS answers urllib and aiohttp `405 Human Verification`
> on every header combination tried, including the exact User-Agent that curl_cffi gets a 200
> with. The block is on the TLS/HTTP2 fingerprint. `impersonate="chrome124"` clears it and
> `chrome110` does not, so the version is load-bearing. Sessions are thread-local, because
> curl_cffi sessions are not thread-safe and the ATS adapter fetches one board per pool thread.
> A missing `curl_cffi` is called out with its own `status=dependency_missing` rather than
> folded into a board verdict — otherwise a missing wheel deactivates the whole platform.
>
> Separately, iCIMS *also* parses the UA string: it rejects the repo's `Chrome/124` — which is
> malformed, Chrome never emits a bare major version — and accepts `Chrome/124.0.0.0`. Hence
> `UA_FULL`.

Three parsing traps, all found by testing a **third** tenant (2026-09-03):

> **(1) The location is wherever the theme puts it.** One tenant uses a header column
> (`col-xs-6 header left`), another buries it in `additionalFields` as an `iCIMS_JobHeaderTag`
> behind a map-marker glyph. A layout-keyed regex found the first and returned `""` for the
> second — and an empty location fails `is_india`, so that board's every posting was dropped as
> non-India while the board itself looked perfectly healthy. What IS constant is the
> screen-reader label iCIMS emits for the field (`sr-only field-label` → "Location" / "Job
> Locations"): accessibility markup, not theme configuration. Match that, then take the next
> span carrying text.
>
> **(2) `APJ-IN-Remote` is a real India job the gate rejects.** iCIMS locations are
> hyphen-delimited codes, and the only India token there is the bare country code `IN`, which
> `is_india` does not match — and must not, because `US-IN-Indianapolis` is Indiana. POSITION
> disambiguates them, and position is knowledge about iCIMS's format, so `_icims_location()`
> resolves it in the fetcher: the country is the first segment, unless the first is a
> super-region (`APJ`/`EMEA`/…), in which case it is the second. India resolves → ", India" is
> appended so the **unmodified** gate sees a real country name. Do not relax `is_india` instead.
>
> **(3) The detail address can be WORSE than the listing's.** One live posting's JSON-LD read
> `Remote` / `UNAVAILABLE` / `IN` — iCIMS fills absent address parts with the literal string
> `UNAVAILABLE`, and `addressCountry` is a bare code. Joined naively that is
> "Remote, UNAVAILABLE, IN", which fails the gate — so buying the date **cost the job**: the row
> was dated and then dropped as non-India. Placeholders are discarded and the country code
> expanded before the detail location replaces the listing's.

**Trakstar Hire** (formerly RecruiterBox; `{slug}.recruiterbox.com` 301s to
`{slug}.hire.trakstar.com`). Server-rendered HTML, a stable `/jobs/{code}/` URL, and a fully
structured city/state/country. India density is the best of the three — chargebee, browserstack,
capillary, zeta, darwinbox, exotel, icertis and toppr are all on it.

Audited across 9 live tenants (2026-09-04). Unlike iCIMS and SuccessFactors there is **no
theme-dependent field** here: every tenant rendered a title and a city/state/country location
identically, so the card parser needed no work.

> **It paginates, and it does not look like it.** The careers page renders 25 openings and shows
> no pagination control, no "load more" and no next link — so a single GET looks complete. One
> live tenant's own header read "43 Openings" while the page carried 25: a **silent 42% loss**,
> the same truncation class as SmartRecruiters and SuccessFactors. The undocumented `limit` and
> `p` query parameters both work (`limit=100` returned all 43; `limit=10&p=2` returned a
> disjoint 10), so the walk asks for a large page and pages on until the site stops producing
> new ids.

> **It publishes NO posting date, anywhere.** Checked every public surface: the openings list,
> the job page, JSON-LD (none present), a relative "N days ago" string (none), and
> `sitemap.xml`, whose `<lastmod>` is a fixed `2017-03-07` on every job and is therefore **not**
> a posting date — using it would be exactly the fake-date bug the freshness gate exists to
> prevent. The old public API (`api.recruiterbox.com`, `app.recruiterbox.com/widget/{id}/
> openings/`) answers 401/400 without credentials.
>
> So every Trakstar row is `published=None`: **written to the corpus, never delivered.** That is
> a deliberate, documented state — the value is recall and dedup coverage against the same job
> reposted by an aggregator — and it is declared in `ATS_DATELESS` so a 100% `no_date`
> deliverability reading has an explanation rather than looking like a bug. No detail GET is
> spent either: a row that can never be delivered has not earned one. **Do not "fix" this by
> stamping `now()`.**

**SuccessFactors** (SAP Career Site Builder). The slug is the **site host** (`jobs.sap.com`),
because SF sites live on the customer's own domain — there is no vendor host to interpolate a
tenant into, which is also why SF is absent from the Common Crawl and Wayback importers and has
to come from probing company domains instead.

**Server-side India scope.** `locationsearch=India` is a real location facet, verified two ways:
`locationsearch=Indiana` returns 0 rows on a site whose India feed is full, and on a second
tenant the unscoped feed returns Urbandale / Enkhuizen / Luling while the scoped one returns
only Bangalore.

**Tenants differ enormously in what they publish, and that shapes the whole fetcher.** Measured
across two live tenants on 2026-09-03:

| | listing tile | job page |
|---|---|---|
| **Universal (CSB's own markup)** | `<li class="job-tile job-id-N" data-url="…">` and the `jobTitle-link` anchor — id, url, **title** | — |
| **SAP** | 25 tiles/page | full microdata: `datePosted`, `title`, address, `hiringOrganization` |
| **Bayer** | 10 tiles/page | `description` and `industry` only — **no date anywhere, in any format** |

So **title and url come from the listing** (free, present on every tenant) and the detail GET is
**best-effort enrichment** for date, location and experience. A tenant that publishes no date
yields rows with `published=None` — corpus-only, never delivered, the same honest state as
Trakstar — and logs `status=no_dates` so that is distinguishable from a parser regression.

> Three traps, each of which cost a silent total failure while this was being built.
>
> **(1) Reading the title from the DETAIL page.** It works on SAP and yields nothing on Bayer,
> whose page has no `itemprop="title"` — so every row was dropped as title-less and a live site
> with real jobs looked simply empty. The title is on the tile; take it from there.
>
> **(2) A hardcoded page size.** `startrow` is a real ROW offset and the page size is
> per-tenant (SAP 25, Bayer 10). Assuming 25 and stopping on a "short" page cut Bayer off after
> its first 10 postings, with no error — the SmartRecruiters truncation bug again. The size is
> now learned from page 1, and the walk terminates on observable facts only: a replayed page, a
> page shorter than this tenant's own first page, or the cap.
>
> **(3) `datePosted` is Java's `Date.toString()`** — `Fri Aug 28 02:00:00 UTC 2026` — which
> `datetime.fromisoformat` cannot read, so `_epoch_or_iso` returns `None` for it. `_sf_date`
> parses it explicitly. Without that every SF job is ingested and never deliverable: the Ashby
> `publishedAt` failure mode exactly.
>
> The microdata also arrives in BOTH shapes and which one a field uses is not guessable —
> `datePosted` is a `content="…"` attribute, `hiringOrganization` and `description` are element
> TEXT — so `prop()` tries both.
>
> The site's own `sitemap.xml` is a Google-jobs RSS feed of every posting, which looks like a
> shortcut. It is not: it carries `g:expiration_date` and **no posted date**.

**Depth is deliberately shallow** (`ATS_SF_MAX_PAGES=6`, not the shared 30-page cap). The listing
is recency-ordered, so depth buys backfill rather than freshness while costing a paced detail GET
per row — the mirror image of the niche listings, which are unsorted and must be swept whole.

**HireBridge.** A board is a numeric company id (`cid`), which is still one string, so it is a
fetcher rather than an adapter. One request returns the whole board — the largest tenant checked
served all 850 openings in a single 620KB response — so there is no pagination to get wrong.

> **The fingerprint runs OPPOSITE to iCIMS, and that cost a wrong call.** `chrome124` — the one
> profile iCIMS *requires* — is the single profile HireBridge refuses, answering a 12KB "Blocked
> — Sorry for the inconvenience" page. `chrome120`, `firefox133`, `safari17_0` and `edge101` all
> get the real 48KB page from the same IP in the same second. HireBridge was written off as
> IP-blocked for a week on the strength of `chrome124` alone. `CFFI_PROFILE` holds the mapping
> and sessions are cached per profile, so the two platforms cannot end up sharing one. **Check
> several fingerprints before calling a host blocked.**
>
> **The location is a GROUP HEADER, not a field.** The page emits `<span class="groupbyname…">
> City</span>` and then the jobs for that city, so a parser reading each `<li>` in isolation gets
> a title and no location at all — and an empty location fails `is_india`, dropping the board
> silently. That is the iCIMS bug in a new place. The header's class differs by tenant
> (`groupbyname` vs `groupbyname-simple`), so the prefix is matched, never the exact class.
>
> **An unknown `cid` answers 200**, with a "Hirebridge ATS Error" page — so status alone would
> record a phantom board as alive-but-empty forever. Both the fetcher and the prober predicate
> require a real job-detail link.
>
> **Hrefs are HTML-escaped** (`&amp;jid=611118`), so the separator before `jid` is `;`, not `&`.
> Reading parameters without unescaping returned zero jobs from a full board.

Like Trakstar it publishes **no posting date on any surface** — the listing and the job page were
both checked for ISO, US-style, month-name and relative dates, for date `<meta>` tags and for
JSON-LD. Its rows are `published=None`, corpus-only, and `hb` is declared in `ATS_DATELESS`.
India presence is real but modest: one live tenant carried 14 India postings out of 60.

**Taleo** (Oracle Taleo Enterprise). `slug` is the **zone** (`cu` for `cu.taleo.net`). Still
slug-shaped: the two other coordinates a request needs — the career-section number and the
`portal` code — are DERIVED from the zone and cached, so nothing compound goes through the slug
column.

Unlike Trakstar and HireBridge, **Taleo publishes a real posting date**, so its jobs are
deliverable. Measured on a live zone: 200 rows, 200 dated, 200 located.

> **The 400 that was misread.** This platform was written off as a session-bound API with a
> version-varying schema, because `POST /careersection/rest/jobboard/searchjobs` answers
> `400 An Error Occurred in TEE`. It is neither. The **documented** body — the one in
> circulation, carrying `fieldData` / `filterSelectionParam` /
> `advancedSearchFiltersSelectionParam` — is what it rejects. A minimal `{"pageNo": N}` returns
> 200 with a full `requisitionList`, from a cold session, on every TLS profile tried. Six
> profiles return identical responses, so unlike HireBridge no profile choice matters here.
>
> **Columns are read by NAME, not position.** A row's `column` is a bare array whose contents
> are the career section's configured column list — indexing it is indexing someone's
> configuration, which is the assumption that cost a bug on SuccessFactors, iCIMS and
> HireBridge. Taleo names two of them: `linkedColumn` is the title's index and
> `locationsColumns` the locations'. The date is the one column Taleo does **not** name, so it
> is FOUND by parsing each remaining column rather than assumed to be last. Only one zone was
> reachable to develop against, and a positional guess from a single tenant is exactly the
> mistake to avoid.
>
> **A zone publishes several career sections and usually only one is real** — the rest answer
> 200 with a ~1.5KB empty shell. `_tl_resolve` sweeps them for the one that yields a portal
> code, caches the answer per process, and returns a health verdict when none does.

**Discovery is the open half.** A zone code is opaque and assigned (`cu`, not `colorado`), and
every company-name host tried was NXDOMAIN, so zones have to come from a crawl the way ORC's
hosts do. The prober predicate exists (`tl`) and fails closed; a candidate source does not.

### Oracle ([`adapters/oracle.py`](../src/adapters/oracle.py) + [`sources/oracle.py`](../src/sources/oracle.py))

Oracle Recruiting Cloud (ORC) via the public `hcmRestApi/.../recruitingCEJobRequisitions` JSON
API. No auth, no POST, no browser.

**Why it is a kind of its own and not an ATS fetcher.** Every fetcher in `sources/ats.py` is
addressed by ONE string, because those platforms interpolate a single tenant slug into a fixed
host. ORC does not: a board is a **(host, siteNumber)** pair — `eeho.fa.us2.oraclecloud.com` +
`CX_1` — where the host encodes the customer's pod and region and the site number selects one of
several career sites one customer may publish. That is the Workday shape, so it gets the Workday
treatment: its own table, its own adapter, its own switches.

Measured against a live tenant, 2026-08-29:

- **200 rows per request**, `offset` pages cleanly (page 2's ids disjoint from page 1's), and
  `TotalJobsCount` comes back on every page so the loop terminates on the API's own count.
- **`PostedDate` is a real date on every row** — 180 of 180 on a full India-scoped fetch. No
  second request is needed for the date, which is what makes ORC cheaper than iCIMS and SF.
- `sortBy=POSTING_DATES_DESC` works, so a bounded walk sees the newest postings first.
- `selectedLocationsFacet=<id>` is a **server-side geo filter**: 2,237 → 167 postings on the
  tenant it was developed against.

> **THE FACET ID IS PER-TENANT — never hardcode it.** This shipped briefly as one constant, on
> the evidence of a single tenant plus Oracle's own careers UI using the same value. Measured
> across 8 live tenants on 2026-09-03, that id returns `TotalJobsCount: 0` on the other 7 —
> they are all reachable and healthy, they simply do not share Oracle's geography keys
> (JPMC `…289360`, EXL `…467203`, Marriott `…295773`, NMIMS `…317048`).
>
> The failure mode is what makes this worth a warning rather than a footnote: a wrong id does
> not error, it returns an **empty board**, which the adapter records as `ok=True,
> india_count=0`. The board keeps a clean health record, ticks through probation, and is parked
> on the 7-day dormant cadence. The platform goes quiet everywhere except the tenant it was
> developed against, and nothing anywhere says so.
>
> So `resolve_location_id()` reads the id from each tenant's own `locationsFacet` (one request,
> cached per process), matching the facet **name** exactly — never as a substring, because the
> tree carries "India" next to "Indiana, United States". A tenant with no matching node falls
> back to an unscoped fetch filtered by `is_india`: more requests, identical jobs, never a
> silent zero.
>
> **Do not use `keyword=India` as the geo filter.** It is a full-text search over the whole
> requisition; on the tenant above it returned postings in Singapore and in Nashville, Tennessee.
> The location facet is the filter; the keyword is not.
>
> **`expand=requisitionList` is required.** Without it the response is still 200 with a
> valid-looking `items` array that simply has no rows key in it — so every board reads as empty,
> or a reader that assumes the key raises and records a healthy board as a failed fetch.
>
> **The detail call is a different resource.** Experience comes from
> `recruitingCEJobRequisitionDetails` with a **quoted** id (`finder=ById;Id="340500",siteNumber=CX_1`).
> `recruitingCEJobRequisitions` with a detail finder answers 400, which reads like "this tenant
> has no detail API". The listing's own short teaser is tried first and for free, so the GET is
> skipped whenever it already states a number, and the boilerplate `CorporateDescriptionStr` /
> `OrganizationDescriptionStr` blocks are deliberately excluded — they are the identical "about
> the company" text on every req, and feeding them to the experience parser makes it fire on a
> company fact instead of a requirement.

**Discovery: [`tools/oracle_discover.py`](../tools/oracle_discover.py).** ORC does not fit
`ats_prober.py` — there is no slug to interpolate, and a pod code (`eeho`, `jpmc`) is not
derivable from a company name, so brute force is ~457k hosts per region. Instead: harvest hosts
from the Wayback CDX index per host family, ask each host for its own sites, validate, upsert.

- **Sites are asked for, not guessed.** ORC publishes `recruitingCESites`, listing every career
  site with its `SiteNumber` and `StatusCode` — so unlike the Workday prober, which sweeps a
  hand-written list of plausible site names, this is told the answer.
- **One board per host.** Measured: three sites on one tenant (a main board, a Chase-branded
  board, an alumni board) returned **byte-identical requisition ids**, and every site on a host
  reports the same `TotalJobsCount`. The site controls branding, not which reqs exist. Seeding
  several sites per host would fetch the same jobs repeatedly and write the same `_id`s from
  different URLs.
- **`StatusCode` is the only thing separating a live site from a dead one.** Most sites on a
  tenant are decommissioned — the names say so out loud ("FOR REFERENCE ONLY - REPLACED BY",
  "Backup", "Baseline DO NOT UPDATE") — and they still answer the jobs API perfectly, so probing
  cannot tell them apart. On one tenant only 1 of 6 sites was `ORA_ACTIVE`.
- **Oracle's own dev pods are filtered by hostname.** A `-dev13-` host advertised 6,221 test
  postings and is otherwise indistinguishable from a real employer. The pattern is
  delimiter-anchored so a company legitimately named Devoteam or Trendyol survives it.
- **`has_india` is measured, not assumed.** The registry seeds a board with `has_india=1` onto
  the aggressive `new` tier and everything else onto the 7-day dormant cadence, so a blanket
  `True` would put a catalog full of US universities on the fast queue forever.

Dry run is the default; `--execute` writes. Verdicts are checkpointed, so a killed run resumes.

**Known gap: experience.** Oracle states seniority as a career-level code
(`ExternalQualificationsStr: "Career Level - IC4"`), not as years, so the JD parser correctly
returns `None` for most reqs — 1 of 5 in a live sample. Mapping `IC1..IC6`/`M1..M5` to bands
would raise coverage, but a wrong band is worse than none (the 2026-08-27 audit found
title-inferred experience agreeing with the JD **0 times out of 72**), so nothing is invented
here. If it is added later it belongs behind `experience_source="board_label"`.

### Workday ([`adapters/workday.py`](../src/adapters/workday.py) + [`sources/workday.py`](../src/sources/workday.py))

MNC/GCC careers via Workday's public `wday/cxs` JSON API (POST, `searchText: "India"`, paged).
Transport is `curl_cffi` with Chrome impersonation. Boards from the registry; outer
`ThreadPoolExecutor(WORKDAY_FETCH_WORKERS=24)`, one board per thread.

- **Thread-local curl_cffi sessions:** curl_cffi sessions are **not thread-safe**, so each pool
  thread gets its own via `threading.local()` (sharing one across threads was the original bug
  here).
- **Serial JD fetch with jitter:** after India+tech filtering, the short surviving list gets JD
  detail GETs run **serially on the caller's own thread and session** (`0.3–1.0s` jitter) —
  deliberately *not* a nested pool. All detail GETs hit the same throttling host, so serial +
  jitter is gentler; cross-board concurrency is the outer pool's job. Dates come from the
  listing's "Posted N Days Ago" via `parse_relative_date`.

### JobSpy ([`adapters/jobspy.py`](../src/adapters/jobspy.py))

The T1 volume tier, queue-backed: a target is one **(term × location × site)** drawn from
`listing_targets`, 44 terms × 12 locations × 3 sites. Indeed answers a plain IP; LinkedIn and
Naukri are proxied. Separate per-tick budgets for proxied and non-proxied work, so a dead phone
cannot starve the board that never needed one.

**Not one transport any more.** `sources/jobspy.py::native_fetcher_for` is a seam: a site with
its own client is dispatched to it, and everything above — queue, proxy pool, throttle, verdicts,
tiering, metrics, alerting — is unchanged.

| Site | Transport | Why |
|---|---|---|
| Indeed | `jobspy` library + `indeed_raw.py` | jobspy's cursor paging is correct; the raw capture recovers the date and city it discards |
| **LinkedIn** | **`sources/linkedin.py`, ours** | jobspy loses the posting date on ~98% of fresh jobs and skips whole ranges of results — see [linkedin-adapter](./linkedin-adapter.md) |
| **Naukri** | **`sources/naukri.py`, ours** | jobspy sends an `Nkparam` captured in 2024, so every request is refused `406`; minting that one header returns 100 complete rows per request — see the Naukri section below |

`_pub` is pandas-aware (handles NaN, `Timestamp`, ISO, `date`) → real datetime or `None`.

### Naukri ([`sources/naukri.py`](../src/sources/naukri.py))

**Inside the JobSpy tier, not a source of its own.** Naukri used to be a headed-browser adapter
here, needing patchright, xvfb and a second server -- and it had never returned a single row.
Since 2026-08-08 it is a plain HTTP client on the same seam LinkedIn uses, gated by
`JOBSPY_ENABLED` with the other two boards.

**What the 406 was.** `jobapi/v3/search` answers `406 recaptcha required` to python-jobspy from
every IP, which read like an unbeatable captcha wall. It is neither a captcha nor a wall: the
endpoint gates on ONE header, `nkparam`, and jobspy sends a hardcoded value from 2024. The header
is computable --

    nkparam = base64( RSA_PKCS1v15( "v0|<epoch_millis>|121_srp" ) )

against a 512-bit public key shipped in the page bundle. Minted per request (~50µs), because a
token is tracked by ciphertext and dies ~4 minutes after minting.

**It needs no second request.** The search row carries `createdDate` (exact epoch millis),
`experienceText`, the full `jobDescription`, salary and skills, and returns **100 rows** per
request. So none of LinkedIn's second-stage machinery applies -- no `detail_status`, no
enrichment sweep, no delivery grace period. Measured on a live run: 692 jobs written, 100% with
a banded experience and 100% with a posting time.

**Coverage: 95.8%, measured properly (95% CI 92-98%).** The baseline is a **keyword-less,
department-less feed scoped to one city** -- city is independent of what the job IS, so it cannot
correlate with our vocabulary or with the employer's department tag. It has to be a CITY feed
because Naukri only sorts a result set it can hold: a city feed (~13k) is strictly monotonic by
freshness, the country feed (669k) is not. An earlier attempt used the unfiltered country feed and
produced a figure that had to be thrown away.

Reading the 8 misses matters more than the number: every one is our classifier keeping a non-tech
job ("Assistant Highway Engineer", "Graduate Engineer" at a construction firm, "Inside B2B Sales
Executive"). Of the real tech jobs in that sample, **182 of 182** were found.

**Coverage comes from two paths.** Naukri publishes its own department taxonomy
(`functionAreaIdGid`), so a `dept:tech` target asks for "all fresh jobs in the four tech
departments" -- coverage by construction rather than by vocabulary, and ~50x cheaper per job. It
is not sufficient alone (only 75% of tech jobs carry one of those departments; the rest sit in
`Other` or under `Consulting`), so the 146-term keyword matrix runs too. Union ≈99% of the
population the two sample from.

**One location, not twelve.** The city split exists to buy depth on a board that returns few rows
per query. Naukri returns 100 and pages by freshness, and its India-wide feed was measured to
already contain **217 of 217** of every city's fresh jobs across 3 terms x 6 cities. So
`locations_for("naukri")` is `["India"]` -- 147 targets instead of 1,752, with nothing lost.

### Wellfound (headed browser)

Needs a **headed** stealth browser (`patchright`, a stealth Playwright) because DataDome blocks
plain HTTP. Run under **xvfb** on the server. It reads `/role/l/{role}/india` SEO pages, walks
the `__NEXT_DATA__` Apollo state, and dates from the `liveStartAt` epoch. OFF by default.

### Niche ([`adapters/niche.py`](../src/adapters/niche.py) + [`sources/niche.py`](../src/sources/niche.py))

Unstop (public JSON), Cutshort (Next.js `__NEXT_DATA__` blob), Internshala (server-rendered
HTML, iterated per tech-category slug). India-native, HTTP-only (one shared curl_cffi session,
no browser/proxy). `_pub` handles Unstop's `GMT+0530` stamp, ISO (naive = UTC), then
relative-date, else `None`.

- **Depth, not cadence.** None of the three listings is recency-ordered and none accepts a sort
  parameter, so a shallow read cannot see a new posting *at all*. The fetchers walk each listing
  to exhaustion (bounded by `NICHE_*_MAX_PAGES` rails) and let the ledger absorb the repeats;
  `FRESH_MODE` does **not** shorten these walks.
- **Empty vs unreachable.** `SourceUnreachable` (page 1 dead everywhere) is distinguished from an
  empty listing; a later-page failure keeps what was collected. One dead platform can't cost the
  other two, but a total outage raises so the circuit breaker counts it.
- **Cutshort dates cost a detail GET.** The listing carries no date field; the date lives on each
  job's page as JSON-LD `datePosted`. Bounded by `NICHE_CUTSHORT_DETAIL_BUDGET` and rotated per
  run so successive runs sweep the corpus.
- **`source_scoped = False`.** Each job carries its platform's skills in `RawJob.extra` so the
  classifier judges it on real signal — Unstop's API has no category filter, so batch-level trust
  would relabel every non-tech title it fetches.

> **Full detail: [niche-adapter.md](./niche-adapter.md).**

---

## Design decisions & rationale

- **Tiered structured ingestion, not a browser/VLM agent.** The differentiation is fetching from
  **structured public JSON APIs** (Greenhouse/Lever/Ashby/SmartRecruiters/Workable/Breezy/
  Workday, plus India-native ATS). Structured feeds give **stable source IDs → free dedup** and
  real posting dates, at a fraction of the cost/fragility of driving a headless browser + VLM
  over rendered pages. Browsers are used only where there's no API (Naukri, Wellfound) and are
  OFF by default.
- **Fetch-only adapters ("strong seams, dumb fillings").** An adapter's entire job is
  `fetch() -> [RawJob]`. No DB, no classify, no push. The design budget is spent on the data
  model (`RawJob`) and the module boundary, not on clever per-source logic. This is what lets a
  source be toggled off in isolation.
- **Real-date-or-`None`, never `now()`.** The freshness gate is only trustworthy if dates are.
  Each adapter normalizes its own source's format; an unknown date stays `None` (stored, never
  delivered).
- **India gate at the global adapters only.** Global boards (ATS/Workday) must be filtered to
  India; India-native sources must not be (their "Remote" is India-remote). Applying the gate at
  the fetch boundary — not in the pipeline — is what keeps both foreign-remote-eligible and
  small-Indian-company jobs.
- **N+1 avoidance and gentle pacing.** Detail GETs (SmartRecruiters experience, Workday JDs) are
  spent only on postings that already passed India+tech, and paced serially with jitter against
  the same host — precisely to avoid the N+1 blowup and IP throttling.
- **Word-bounded regex, never substring.** `is_india`, `classify_category`, and the intern/
  fresher patterns are all boundary-anchored (the airport-code removal above is the canonical
  example). An agent must not relax these to substring matches.
