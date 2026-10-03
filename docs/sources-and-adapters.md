# Sources & adapters

> **Multi-domain plan (accepted, not implemented):** all four live adapter families must
> contribute to the bot's calibration corpus. “No role filter” is not the same as complete
> coverage, and naive role × location multiplication exceeds current proxy capacity. See
> [multi-domain-source-expansion-plan](multi-domain-source-expansion-plan.md) for source-specific
> widening, reconciliation, provenance, metrics, and exit gates.

Every job enters the feed through an **adapter**. Adapters are **fetch-only**: they pull jobs
from a platform and return `[RawJob]`. They never touch the DB, never deduplicate, and never
push to the bot — all of that is the [pipeline](./pipeline-and-filtering.md)'s job. This is what
makes sources swappable: turning one off can't affect the others.

Two layers:

- [`src/adapters/*`](../src/adapters/) — the contract-facing layer. Each defines a class
  implementing the `SourceAdapter` Protocol, maps raw source data into `RawJob`s, applies the
  India location filter for global sources, and (for ATS/Workday) owns the fetch-pool concurrency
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
(job domain), `source_tag` (provenance, e.g. `ats:greenhouse`), and `extra`
(description/department evidence used by normalization and scam checks).

`SourceAdapter` (a `@runtime_checkable` Protocol): attributes `name`, `needs_enrichment`
(False = structured → lands `processed`; True = RSS → lands `pending`), the legacy
`source_scoped` marker, and the single method `fetch() -> List[RawJob]`. `source_scoped` must not
be interpreted as role truth in the multi-domain system.

**Dates are the adapter's responsibility.** Each source has its own date format, so each adapter
normalizes to a real `datetime` or `None` — **never a `now()` guess**. A fake `now()` would
poison the freshness gate (a months-old job would look brand-new and get pushed). This is a hard
guardrail.

The orchestrator ([`src/orchestrator.py`](../src/orchestrator.py)) holds the `SOURCES` registry
(name, factory, cadence, enable-flag, deliver-flag) and runs each enabled adapter through
`pipeline.ingest` in isolation. See [architecture](./architecture.md).

---

## The India gate (global adapters only)

The two **global** adapters — ATS and Workday — apply `is_india(loc)` (from
[`categorize.py`](../src/pipeline/categorize.py)) **at job level inside `_fetch_board`**. The old
technology category gate was removed:

```python
if not url or not title or url in seen or not is_india(loc):
    continue
```

JobSpy and Niche use India-scoped retrieval. Wellfound instead preserves structured locations,
remote scope, and accepted remote countries and sends them through the shared tri-state location
contract; blank geography is unknown, never invented as India. `is_india` uses
word-boundary matching over India/Bharat keywords, 150+ cities, all 28 states + 8 UTs, IT
neighborhoods/tech-parks, and global-remote patterns.

> **Airport-code bug family.** Bare 2–3 letter airport codes (`blr`, `hyd`, `del`, `amd`, …)
> were **removed** from the city regex: as `\b`-bounded tokens they false-matched foreign
> strings ("Del Mar, CA", "Del Rio, TX", "AMD", "Boulogne-sur-Mer"). ATS location fields use
> full city names, so the recall cost is ~nil and the gate stays precise. Do not re-add them.

---

## Per-platform handling

| Adapter | `name` | Transport | `source_scoped` | India gate |
|---|---|---|---|---|
| ATS (6 global + 4 India-native ATS + Oracle Recruiting Cloud + iCIMS + Taleo + Trakstar + HireBridge) | `ats` | urllib JSON APIs; curl_cffi for iCIMS | False | yes (job-level) |
| Workday | `workday` | curl_cffi JSON (`wday/cxs`) | False | yes (job-level) |
| JobSpy (Indeed/LinkedIn/Naukri) | `jobspy` | native HTTP clients | False | retrieval-scoped |
| LinkedIn | `jobspy` (same queue) | **our own guest-API client** | False | no (India-native) |
| Niche (Unstop/Cutshort/Internshala) | `niche` | curl_cffi JSON/HTML | False (per-job `extra`) | no |
| Wellfound | `wellfound` | curl_cffi + resolved Apollo state | False | shared tri-state contract |

All six declare `needs_enrichment = False` — they run the **structured full gauntlet**. (The
RSS path, which uses `needs_enrichment=True` and lands `pending` for the enrichment worker, is a
separate discoverer — see [architecture](./architecture.md#the-rss--enrichment-path).)

### ATS ([`adapters/ats.py`](../src/adapters/ats.py) + [`sources/ats.py`](../src/sources/ats.py))

Covers Greenhouse (`gh`), Lever (`lv`), Ashby (`as`), SmartRecruiters (`sr`), Workable (`wk`),
Breezy (`bz`) — the 6 global — plus the 4 India-native ATS Keka (`ke`), Zoho Recruit (`zr`),
greytHR (`gt`), Zappyhire (`zp`), Oracle Recruiting Cloud (`oc`, whose slug is the tenant
host; see [its own section](#oracle-recruiting-cloud-oc)), iCIMS (`ic`; see
[its own section](#icims-ic)) and Oracle Taleo Enterprise (`tl`, whose slug is
`zone/section`; see [its own section](#oracle-taleo-enterprise-tl)), Trakstar Hire (`tk`;
see [its own section](#trakstar-hire-tk)) and HireBridge (`hb`, whose slug is the numeric
company id; see [its own section](#hirebridge-hb)). Boards come from the
SQLite registry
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
- **Selective durable details:** Greenhouse, SmartRecruiters, Workable, Oracle, iCIMS and Taleo list rows are cheap.
  Only India/fresh candidates create idempotent SQLite `detail_work` units; their descriptions are
  fetched in a bounded drain and converted to `RawJob` independently. Lever and Ashby already
  carry duties in their list payload. See
  [bounded discovery and details](./bounded-discovery-and-details.md).
- **ETag / 304 conditional GET** where supported (Greenhouse, Lever, Ashby, SmartRecruiters,
  Breezy): sends `If-None-Match`. A 304 is accepted only when the registry already has a complete
  snapshot produced by the same validator scope and classification version; it preserves that
  snapshot and advances cadence. Otherwise the stale validator is cleared and a full response is
  required. Workable/Keka/Zoho/greytHR/Zappyhire/Oracle/iCIMS/Taleo/Trakstar/HireBridge have no ETag
support (always
  full fetch). For Oracle this was tested, not assumed: no `ETag` or `Last-Modified` is sent, and
  `If-None-Match` / `If-Modified-Since` get a full `200` on the listing and the detail.
- **No board-local N+1 loop:** SmartRecruiters details are durable per-listing work, not the first
  N rows of each board. One failure retries only that posting and cannot block its siblings.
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

#### iCIMS (`ic`)

`fetch_icims` in [`sources/ats.py`](../src/sources/ats.py) reads the HTML career site
`https://{slug}.icims.com/jobs/search`. The slug is the whole subdomain label
(`careers-quest`, `uscareers-msci`). Measured 2026-10-03 on 15 live tenants.

- **A browser TLS handshake is required.** `urllib` gets `405 Human Verification` with any
  User-Agent. `curl_cffi` as chrome120, 124, 131, 136, safari17 or firefox133 gets `200`; as
  chrome110 or edge101 it gets `405`. `_get_text_as_browser` is the helper for this: it keeps
  the request gate, the bounded read and the typed failure of the other HTTP helpers.
- **`searchLocation=India` is a country filter** (`ATS_IC_LOCATION`). It returned exactly the
  India rows on the three tenants that have them (Shure 7 of 7, Walter P Moore 30 of 30,
  Quest 2 of 2) and zero rows on a tenant whose only "IN" is `US-IN-Indianapolis`.
  `searchKeyword=India` is a text search and returns the Indianapolis rows; never use it.
- **The card is configured by the tenant's theme.** The same field is in a header column on
  one tenant and in a definition list on the next, so fields are read by their label, in both
  shapes. The location label is "Location" or "Job Locations" on most tenants, split into
  "Location : City" / "Location : State/Province" on one, and missing on two ("Metro Area",
  "Address"). Under the country scope a row with no readable location is therefore still an
  India row by the vendor's own filter (`india_context`); the job page's address replaces
  that context. A theme can cost a location text, never a whole board.
- **Location codes are read by position.** `APJ-IN-TG-Hyderabad` and `IN-KA-Bengaluru` are
  India; `US-IN-Indianapolis` is Indiana. A two-part code is ambiguous (`IN-Bangalore` on one
  tenant, `IN-Fort Wayne` on another). It is read as a country, which can only cost one detail
  request: the job page's `addressCountry` is the location truth before a job is stored.
- **The date is on the job page, not in the list.** The job page (with `in_iframe=1`) has a
  JSON-LD `JobPosting` with `datePosted`, the description and the address. `datePosted` is a
  calendar date (`2026-10-01T04:00:00.000Z`), so the policy is the 48-hour day policy. An
  India row with no list date buys ONE detail request (`date_from_detail`); a card label such
  as "3 weeks ago" is a `stale_hint` that saves it. See the rule in the
  [decisions log](./decisions-log.md).
- **`datePosted` can be generated.** A tenant that hides its posted date gets
  `datePosted = time of the request minus two years`. Two requests four seconds apart
  returned values four seconds apart. `_icims_posted` rejects it, so those jobs have no date
  and are never delivered (Shure: all 7 India jobs).
- **Paged, never capped.** 20 or 50 cards per page, by tenant; the pager states the page
  count. One page per dispatcher unit (`OFFSET_PAGED`; the offset is the page number).
- **No 304.** No `ETag`, no `Last-Modified`, `Cache-Control: no-store`.
- **The company** is the name the site states (`<title>… Job Listings at Walter P Moore`).

**Known limits.** India supply is small: in a sample of 120 live tenants, 2 had India jobs.
The poll tier of an iCIMS board has no freshness signal, because the list has no date; it
comes from the India row count (30 rows: every 3 hours; 2 rows: every 12 hours).

**Discovery.** `tools/ats_prober.py` has the `ic` predicate (a rendered job card, through
`curl_cffi`), and `cc_duckdb_import.py`, `wayback_import.py` and `mention_harvest.py` harvest
`{slug}.icims.com` hosts. `ic` is not in the default monthly sweep; pass `--platform ic`.

**Check it live:** `python tests/manual_tests/live_source_check.py ic --details 10`

#### Oracle Taleo Enterprise (`tl`)

`fetch_taleo` in [`sources/ats.py`](../src/sources/ats.py) reads the JSON search API behind a
Taleo career section: `POST https://{zone}.taleo.net/careersection/rest/jobboard/searchjobs`.
The slug is `zone/section` (`hyatt/1`, `worleyparsons/ext`) and the board id is
`tl:{zone}/{section}`. A zone publishes several career sections, and the section name is the
customer's own (`1`, `2`, `ext`, `ex` were all seen), so it cannot be derived from the zone.
Measured 2026-10-03 on six live zones.

- **Plain HTTP works, and the `tz` header is required.** Without it the search answers
  `500 An Error Occurred in TEE`. The date column is rendered in the timezone that this header
  names: the same row reads `Oct 2, 2026` with `GMT+00:00` and `Oct 3, 2026` with `GMT+05:30`.
  The fetcher sends `GMT+00:00`, so the date it reads is the UTC calendar date.
- **The `portal` code** that the API needs is only in the HTML page of the section. It is read
  once per process (`_taleo_site`). A section whose page has no `portal` code is not a public
  job search: that is a `configuration` failure (a wrong catalog row), not a dead zone.
- **India is a facet value with a per-zone id** (`ATS_TL_LOCATION`). Every answer lists the
  LOCATION facet, 20 values per level, and the id of "India" is read from it (exact name, so
  "Indiana" never matches). A zone where India is not among its 20 largest countries has no
  such value. It is then read unscoped and the location contract filters the rows, so the
  facet can cost requests but never jobs. The answer is kept for the life of the process, so
  every page of one walk uses the same scope.
- **The row is a bare array of the columns the customer configured.** Taleo names two of
  them: `linkedColumn` is the title and `locationsColumns` are the locations. The date is
  found by its shape (`Oct 2, 2026`), never by its position. Two of six zones show no date
  and one shows no location.
- **Location codes** are `Country-Region-City`, and the country is written three ways:
  `IN-MH-Pune`, `IND-MM-Mumbai`, `United States-Florida-Miami`. They go into
  `structured_places` with the country, so the location contract decides and not a text match.
- **The date** is the list column when the zone shows one (day precision, the 48-hour day
  policy). When the list has no date, the row carries `date_from_detail` and the job page
  gives it: the page fills its fields from one positional list, and the posting date is the
  earliest date in it that is not in the future (the other one is the unposting date).
- **The description** is on the job page only (`jobdetail.ftl?job={number}`): the rich-text
  items of the same list, which Taleo marks with `!*!`.
- **`totalCount` is not the row count.** Worley states 155 and shows 142 rows: pages of 25,
  25, 24, 25, 25, 18 and 0. A page past the last one replays the last one. So the walk ends
  on the page arithmetic (`page number x pageSize >= totalCount`) and on nothing else, and an
  answer without `pageSize` and `totalCount` is a `schema` failure. One page per dispatcher
  unit (`OFFSET_PAGED`; the offset is the number of pages already read). Hyatt: 17 units for
  408 India rows.
- **A zone keeps the row list of a page for about five minutes, and the key ignores the page
  size.** The search honours `pageSize` in the body. After any client asks page two with
  `pageSize: 100`, some of the zone's servers answer a plain request of page two with that
  list: rows 101-200, not rows 26-50. A walk at the default size then has rows 26-50 in no
  page. Such an answer still states `pageSize: 25` and holds more rows than that. So the
  fetcher never sends `pageSize`; a page with more rows than the size it states is asked
  again (4 requests at most); a page that stays that way fails as `transient`, and the scan
  queue asks again after 60, 120 and 240 seconds. Its rows are archived but not counted.
  A list kept at a smaller size cannot be told from a normal short page; no client was seen
  to send one.
- **No 304.** `Cache-Control: no-store`, no `ETag`; a conditional POST gets a full `200`.
- **The company** is the section page's title when it names one. Most say "Job Search"; the
  fetcher then returns no name and the adapter uses the catalog's `company_name`.

**Known limits.** On a zone with no date column, every India row buys one job-page request
the first time it is seen (Worley: 142). The poll tier of such a board has no freshness
signal; it comes from the India row count.

**Discovery: [`tools/taleo_discover.py`](../tools/taleo_discover.py).** Neither half of the
slug can be guessed, so `ats_prober` does not fit. The tool harvests `zone/section` pairs
from the Wayback CDX index of `taleo.net`, keeps a section only if its page states a `portal`
code and the jobs API answers with rows, keeps one board per zone (the public section with
the most postings), and reads `india_count` from the zone's own facet. Dry run by default.
`tbe.taleo.net` (Taleo Business Edition) is a different product and is not matched.

A sample of 40 of the about 1,090 index pages (2026-10-03, dry run): 423 pairs in 91 zones.
375 pairs were unreadable (of 25 such zones checked by hand, 22 have no DNS record any
more, 2 timed out, and 1 answers "Career Section Unavailable": customers are leaving the
product), 34 had no `portal` code, 3 were empty and 11 were public sections with rows.
That is 6 boards, and 2 of them list India postings (Hyatt 412, Worley 153). India supply
is small, as on iCIMS; the full index has not been walked.

**Check it live:** `python tests/manual_tests/live_source_check.py tl --details 10`

#### Trakstar Hire (`tk`)

`fetch_trakstar` in [`sources/ats.py`](../src/sources/ats.py) reads the tenant's RSS feed,
`https://{slug}.hire.trakstar.com/jobfeeds/{slug}`, which the careers page links as "Jobs RSS
Feed". The slug is the tenant label (`whatfix101`, `exotel`); Trakstar Hire was RecruiterBox,
and `{slug}.recruiterbox.com` redirects to the same slug. Measured 2026-10-03.

- **The whole board in one request.** Adidev's feed has 133 items and its careers page states
  "133 Openings", but the page itself shows 100 even with `?limit=500`. No paging.
- **The posting date is in the feed.** `pubDate` equals the job page's JSON-LD `datePosted` on
  every job compared (6 of 6 on Whatfix). It is always midnight `+0530`, also for a New York
  company, so it is an India calendar date. It is read as written: converting it to UTC would
  move every job one day back and cut its 48-hour window to as little as 5.5 hours. The cost is
  the other edge: between 00:00 and 05:30 IST a job dated that day is still in the future in
  UTC and reads `no_date` until 05:30 IST; the next visit after that reads it.
- **The place and the description are in the feed.** `job:locationCity`, `job:locationState`
  and `job:locationCountry` (a country name) become a structured place. The country is empty
  on some rows (Exotel: 5 of 31, e.g. `Bengaluru/Gurugram`); there the city text decides. The
  description HTML is complete, so Trakstar is an `inline` platform with no detail request.
- **No 304.** A `Last-Modified` header is sent, but `If-Modified-Since` with that value gets a
  full `200`.
- **Failures.** A tenant that does not exist answers `404` (`absent`). An answer that is not an
  RSS feed is `schema`. A feed over the unit's 4 MiB byte budget is `capacity`: of 3,318
  tenants one feed is that large (4.8 MB, no India jobs); the next is 3.6 MB.

**India supply** (all 3,564 tenant labels found in the Wayback index, 2026-10-03): 3,318 feeds
answer, 1,799 have at least one opening (11,947 jobs, every one dated). 418 tenants list an
India job, but most are accounts that stopped using Trakstar years ago and left openings from
2013-2016 in the feed; the freshness gate drops those. 26 tenants have an India job dated in the
last 90 days: 314 India jobs, 112 of them from the last 30 days (Exotel 25, LEAMS 12, Whatfix
10, Lattice 10, MoEngage 8, BookMyShow 6, ...).

**Discovery.** `tools/ats_prober.py` has the `tk` predicate (a feed with at least one item; an
empty feed is rejected, like `wk` and `sr`), and `cc_duckdb_import.py`, `wayback_import.py`
(both names of the vendor) and `mention_harvest.py` harvest the tenant labels. `tk` is not in the
default monthly sweep; pass `--platform tk`.

Known limit: the `tk` check downloads the whole feed (up to 4.8 MB), so in a slow period a large feed can exceed the prober's 25 s limit and get status 0 (no verdict; the next run retries it).
If that recurs, read only the first 16 KB of the feed: the first `<item>` starts near byte 500 in every feed measured (2026-10-03).

**Check it live:** `python tests/manual_tests/live_source_check.py tk`

#### HireBridge (`hb`)

`fetch_hirebridge` in [`sources/ats.py`](../src/sources/ats.py) reads the JSON API behind
HireBridge's newer career centre:
`https://hbapi.hirebridge.com/careercenter/v2/GetJobListings?cid={cid}&language=en&startrow=1&endrow=5000`.
The slug is the numeric company id (`cid`). The API was found in the Wayback index; it is not
linked from the HTML list page `v3/jobs/list.aspx`. Measured 2026-10-03.

- **The posting date is in the API.** `publicdate` (`8/17/2026`, month first) is the day the
  job went public. It is never earlier than `createdate` (the requisition); `modifydate` moves
  with every edit and is not used. Day precision, the 48-hour day policy.
- **The place and the description are in the API.** `jobloccountry` is a code, written `us`
  or `US`; it is upper-cased. An India place can be only a code with no city
  (`IND- MH- Pune`); the code and the country go into the structured place. A `location`
  object carries `isremote`; `additionalLocations` are places too. The description and the
  skills HTML make the role evidence, so HireBridge is an `inline` platform.
- **Plain HTTP works.** The browser-TLS rule of the HTML pages (`chrome124` gets a block page
  there) does not apply to this host. No 429 was seen at one request every 2 seconds.
- **The answer is JSON encoded twice**: a JSON string whose text is the JSON list. With a
  browser `Accept` header the same string comes inside an XML `<string>` element. Both are read.
- **One request reads the board.** `startrow`/`endrow` pages cover the same rows, but their
  order differs from one full request (Veracode: 50 rows, the same set, a different order
  from row 22), so pages are not used. The answer is about 17 KB per job with descriptions; a
  board too large for the unit's 4 MiB budget fails as `capacity`, and a board at the 5,000-row
  cap is a visible `partial`.
- **An unknown `cid` answers `"[]"`**, exactly like a company with no opening. The fetcher
  cannot tell them apart, so discovery must prove at least one row. A `cid` that is not a
  number is a `configuration` failure and is never sent.
- **No 304.** `Cache-Control: no-cache`; a conditional request gets a full `200`.

**India supply** (all 407 company ids in the Wayback index, read on 2026-10-03): 406 answer,
and 188 companies have at least one opening (10,751 jobs). 12 companies list India jobs (96,
every one dated). 9 of them have an India job dated in the last 90 days: 75 India jobs, 38 of
them from the last 30 days (Numerator 26, Greenway Health 3, Sovos Compliance 3, PRGX 2, ...).
The dates behave like real posting dates: they are spread over many days, and older
requisitions keep older dates (Kibo: a job open since September 2025 still says 9/4/2025). A
date can be in the future: 1 of Numerator's 90 jobs says Oct 5 on Oct 3 (a scheduled date). It
reads `no_date` until that day and is fresh from then on.

**Known limit.** 12 of the 188 boards answer more than the unit's 4 MiB, up to 12 MB for 26
jobs; they fail as `capacity`. None of them lists an India job. `nodesc=1` makes some of them
small (12 MB to 0.2 MB) but not all (4.7 MB stays 4.7 MB), and it removes the description, so it
is not used. A second, smaller request in the same unit cannot help: the unit's budget counts
the bytes of the first one.

**Discovery.** `tools/ats_prober.py` has the `hb` predicate (at least one row from the API).
`wayback_import.py` reads company ids from the query strings of the whole `hirebridge.com`
domain, and `mention_harvest.py` from pasted links. Common Crawl's index is keyed by host and
path, so `cc_duckdb_import.py` cannot find these ids. `hb` is not in the default monthly sweep;
pass `--platform hb`.

**Check it live:** `python tests/manual_tests/live_source_check.py hb`

#### Oracle Recruiting Cloud (`oc`)

`fetch_oracle` in [`sources/ats.py`](../src/sources/ats.py) reads the public
`hcmRestApi/.../recruitingCEJobRequisitions` JSON API. No auth, no POST, no browser. The board id
is `oc:{host}` and the slug is the tenant **host** (`jpmc.fa.oraclecloud.com`), because Oracle
has no vendor host with a tenant path.

Everything below was measured on 2026-10-02 on three live tenants (Oracle, JPMorgan Chase, EXL).

- **One host is one board.** The listing ignores `siteNumber`: no site, a retired site and a
  site that does not exist return the same rows and the same total. A career site controls
  branding only. This is why Oracle is an ATS fetcher and not a registry kind of its own (see
  the [decisions log](./decisions-log.md)).
- **`location=India` is the server-side scope** (`ATS_OC_LOCATION`). It returned exactly the
  India rows on all three tenants (18, 324 and 2,234), and a full unscoped walk of two tenants
  found no India row that the scope missed. A name the tenant does not know is ignored and the
  whole board comes back, so the scope can cost requests but never jobs. The location contract
  still runs on every row. Ten more tenants from the discovery tool (2026-10-03): one all-India
  board matched exactly (155 of 155), seven returned zero rows, and two ignored the name and
  returned their whole US board (40 and 8 rows).
  - Do **not** resolve `selectedLocationsFacet` from the facet list. That list holds only the
    most common locations (18 entries on Oracle's own tenant, none of them India), so the
    lookup fails exactly where India is small.
  - Do **not** use `keyword=India`. It is a full-text search and returns foreign postings.
- **Paged, never capped.** 200 rows per request is the API's maximum (`limit=500` returns
  200). A page is about 350 KB, so the board is read one page per dispatcher unit through
  [`registry/board_scans.py`](../src/registry/board_scans.py), like SmartRecruiters
  (`OFFSET_PAGED`). EXL had 2,234 India rows: 12 units. `TotalJobsCount` can differ from the
  rows by one and is `0` on a page past the end, so a short or empty page also ends the walk.
- **No 304.** See the ETag bullet above. A fast-tier board is read fully every 3 hours.
- **The listing has a date and no description.** `PostedDate` is a calendar date
  (`2026-10-02`), so the freshness policy is the 48-hour day policy. The description fields are
  empty in every list row. Each India-eligible, fresh row therefore becomes a `detail_work`
  unit, and `fetch_ats_detail` reads `recruitingCEJobRequisitionDetails` for the description,
  the secondary locations, the workplace type and the job schedule. The boilerplate fields
  `CorporateDescriptionStr` / `OrganizationDescriptionStr` are left out: they are the same
  "about the company" text on every requisition.
- **Country codes, not text.** Every row carries `PrimaryLocationCountry` and each secondary
  location carries `CountryCode`. They go into `structured_places`, so `Indianapolis, IN,
  United States` is foreign and a US requisition with a Bengaluru secondary location is kept.
- **The job URL names no site.** `https://{host}/hcmUI/CandidateExperience/en/job/{id}` is
  redirected by Oracle to the tenant's active career site, so the link stays right when a
  tenant replaces its site.
- **The company name comes from the catalog.** A host is not a company name, so the fetcher
  returns none and the adapter uses the board's `company_name`.
- **`expand=requisitionList...` is required.** Without it the answer is a valid `200` with no
  row list. A board with no openings still sends the list, empty. A missing list is therefore
  recorded as a `schema` failure and never as an empty board.

**Discovery: [`tools/oracle_discover.py`](../tools/oracle_discover.py).** A pod code
(`eeho`, `jpmc`) cannot be derived from a company name, so `ats_prober.py` does not fit. The
tool harvests hosts from the Wayback CDX index, asks each host for its career sites
(`recruitingCESites`), and keeps a host that has an `ORA_ACTIVE` site, a row list that parses
and a non-zero total. Oracle's own dev and test pods are filtered by hostname. `has_india` is
measured with the same `location=India` scope, and is trusted only when the returned rows
really are in India. The catalog document is `oc:{host}` in `ats_boards`. `company_name` is
the active site's name with the words around it removed ("JPMC Candidate Experience page" →
"JPMC"); it is written only on insert, so a name corrected by hand survives a re-run.

**Known limit: experience.** Many requisitions state no number of years, so the description
parser returns nothing for them (8 of 30 on JPMorgan Chase, 12 of 30 on EXL). Oracle's own
tenant states a career level (`Career Level - IC4`) instead. Nothing is invented for those rows.

**Check it live:** `python tests/manual_tests/live_source_check.py oc` runs the fetcher, the
location and freshness contracts and a few detail requests against three real tenants, with no
Mongo and no writes.

### Workday ([`adapters/workday.py`](../src/adapters/workday.py) + [`sources/workday.py`](../src/sources/workday.py))

MNC/GCC careers via Workday's public `wday/cxs` JSON API (POST, `searchText: "India"`, paged).
Transport is `curl_cffi` with Chrome impersonation. Boards from the registry; outer
`ThreadPoolExecutor(WORKDAY_FETCH_WORKERS=24)`, one board per thread.

- **Thread-local curl_cffi sessions:** curl_cffi sessions are **not thread-safe**, so each pool
  thread gets its own via `threading.local()` (sharing one across threads was the original bug
  here).
- **Durable job details:** after cheap India and preliminary-freshness checks, each listing becomes
  an idempotent `detail_work` row. The bounded compatibility drain fetches the final `startDate`,
  locations, and duties independently; a failed item cannot block a board or disappear on restart.
  The list's "Posted N Days Ago" is an early rejection hint only and is never stored as source
  truth.

### JobSpy ([`adapters/jobspy.py`](../src/adapters/jobspy.py))

The T1 volume tier is queue-backed, but coverage no longer depends on multiplying every role by
every city. Indeed uses one blank-keyword, date-sorted India cursor stream. LinkedIn uses blank
keyword state/UT geography shards plus a delivery-disabled nationwide comparator. Naukri uses all
native departments. The old title searches remain delivery-disabled residual controls so their
unique fresh yield can be measured without becoming production supply. Indeed is direct;
LinkedIn/Naukri are phone-routed. See [coverage backbones](coverage-backbones.md).

JobSpy and Niche record typed per-target outcomes and expose an overall
`success|degraded|deferred` run verdict. A provider-local schema/policy failure stays on that
provider's targets and health scope instead of raising through the adapter-wide breaker. Their
code-defined query manifests are validated and atomically reconciled at process startup; fetch
ticks never mutate catalog membership.

### Dormant revival probes

Dormant boards are still observed within 20 hours. Conditional ATS vendors normally answer with
a cheap 304. Non-conditional ATS vendors compare a compact stable-listing fingerprint after the
list request and skip normalization when unchanged. Workday fingerprints the India listing set
before its per-posting JD requests, so an unchanged dormant tenant avoids the expensive detail
fan-out. A fingerprint/scope/classification-version mismatch forces one full observation; no
listing bodies are retained.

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

This 95.8% figure was a historical **technology-query coverage** measurement, not a claim about
multi-domain coverage. The eight apparent misses were old-classifier false positives. It is
retained as transport evidence only and must not be reused to calibrate the new matcher.

**Coverage comes from the complete native department taxonomy.** Every published
`functionAreaIdGid` is its own durable scan root, including `Other`, consulting, finance, sales,
healthcare, manufacturing, and teaching. This is coverage by employer-applied structure rather
than by guessed role vocabulary. Keyword rows still exist only as delivery-disabled residual
controls; they cannot silently recreate the old production query matrix.

**One location, not twelve.** The city split exists to buy depth on a board that returns few rows
per query. Naukri returns 100 and pages by freshness, and its India-wide feed was measured to
already contain **217 of 217** of every city's fresh jobs across 3 terms x 6 cities. So
`locations_for("naukri")` is `["India"]` -- 147 targets instead of 1,752, with nothing lost.

### Wellfound (browserless, durable)

[`sources/wellfound.py`](../src/sources/wellfound.py) uses the installed `curl_cffi` Chrome 124
impersonation and follows only the resolved `Query.talent` Apollo graph. The priority backbone is
the complete `/location/india?page=N` ring; the source-owned `/browse/tech-jobs` taxonomy supplies
lower-weight residual role roots. Native ID, ID-slug URL, company, description, experience,
locations, remote evidence, and `liveStartAt` survive into `RawJob`; missing job type stays unknown.
The adapter is OFF by default and remains direct-or-disabled. See
[Wellfound and Zappyhire](wellfound-and-zappyhire.md).

### Niche ([`adapters/niche.py`](../src/adapters/niche.py) + [`sources/niche.py`](../src/sources/niche.py))

Unstop (public JSON), Cutshort (official webpage JSON), Internshala (server-rendered
HTML over the versioned native jobs/internships taxonomies). India-native, HTTP-only (one shared curl_cffi session,
no browser/proxy). `_pub` handles Unstop's `GMT+0530` stamp, ISO (naive = UTC), then
relative-date, else `None`.

- **Depth, not cadence.** None of the three listings is recency-ordered and none accepts a sort
  parameter, so a shallow read cannot see a new posting *at all*. The fetchers walk each listing
  to exhaustion (bounded by `NICHE_*_MAX_PAGES` rails) and let the ledger absorb the repeats;
  `FRESH_MODE` does **not** shorten these walks.
- **Empty vs unreachable.** `SourceUnreachable` (page 1 dead everywhere) is distinguished from an
  empty listing; a later-page failure keeps what was collected. One dead platform can't cost the
  other two, but a total outage raises so the circuit breaker counts it.
- **Cutshort is one-stage JSON.** The native ObjectId supplies immutable creation time,
  `postedDate` is retained separately as refresh time, and `sanitizedComment` supplies duties.
  No routine per-job detail request remains.
- **`source_scoped = False`.** This legacy field remains false. Each job carries the platform's
  skills in `RawJob.extra`; the query or slug that found a job is provenance, not a role label.

> **Full detail: [niche-adapter.md](./niche-adapter.md).**

---

## Adding an ATS platform

A new company-board platform is almost never a new adapter. If ONE string addresses one board,
it is a fetcher in [`sources/ats.py`](../src/sources/ats.py), and it gets the dispatcher lane,
the leases, the paged scans, the detail queue and the registry for free. The string does not
have to be a path segment: Oracle's is a whole host. A registry kind of its own (the Workday
shape) costs changes in about 15 files, including the dispatcher, so it needs a measured
reason, not a tidy-looking identity.

Measure first, on at least three live tenants. Every item below was a real bug on a platform
that was built from one tenant.

1. **The fetcher.** `fetch_x(slug, etag=None)` returns `AtsFetchResult(company, jobs, etag,
   outcome, failure_kind, ...)`. Use `_get_text_with_etag` / `_get_json` / `_get_text` for
   HTTP, or `_get_text_as_browser` for a vendor that refuses a plain client by its TLS
   handshake (test several curl_cffi profiles before calling a host blocked). They pass the
   dispatcher's request gate and the 8 MiB response limit, and the first and the last keep the
   failure kind (`rate_limited`, `policy`, `absent`, `schema`).
   A failed first page is `outcome="failed"`. A board with no openings is a success with no
   rows. Never let a broken read look like an empty board.
2. **Archive first.** Call `_archive_rows(code, slug, company, rows, fields)` where the
   response is parsed, before any filter (guardrail 8).
3. **Each job row** carries `id`, `title`, `location`, `structured_places` (with country codes
   when the vendor sends them), `work_mode`, `url` (through `_uniq_url`), `published` (real
   datetime or `None`, never `now()`), `source_posted_value`, `publication_precision`
   (`exact` or `day`) and `publication_provenance`.
4. **The description.** Either the list row carries it (`role_evidence_raw` +
   `role_evidence_source`), or the row carries a `_detail_spec` and `fetch_ats_detail` gets a
   branch for the provider. Declare the platform in
   [`description_capabilities.py`](../src/sources/description_capabilities.py).
   If the list has no date and the detail has one, set `date_from_detail` in the spec: an
   India row then buys one detail request without a list date. Read the date critically:
   a vendor can generate a value where the customer hides the real one (iCIMS does).
5. **Paging.** Never return only the first page. If one page is large, or a board can have
   thousands of rows, read one page per unit: add the code to `OFFSET_PAGED` and accept
   `start_offset`, `max_pages_override` and `known_total`. Measure what ends the walk: a
   total can count rows the vendor does not show, and a page past the end can replay the
   last page (Taleo does both). Never send a page size the vendor's own site does not
   send, and check that a page holds no more rows than the size it states: a vendor can
   keep the answer of one client and give it to the next (Taleo does).
6. **The maps.** `FETCHERS`, `ATS_NAME` and `ATS_SOURCE`, all three. Then the source domain in
   `freshness.POLICIES` (an unregistered source is never deliverable), `_ATS_TOKENS` in
   `pipeline/quality.py`, `_ATS` in `reporting/source_coverage.py`, and `ATS_CODE_KEY` in
   `grafana/_dashboard_lib.py` (then run `grafana/build_dashboards.py`).
7. **Conditional requests.** Test `If-None-Match` and `If-Modified-Since` on a live board. Use
   the ETag path only when the vendor really answers `304`.
8. **Discovery.** A fail-closed predicate in `tools/ats_prober.py`, pinned against known-real
   and known-fake slugs, or a tool of its own when a slug cannot be guessed. A phantom board
   uses a poll slot forever.
9. **Tests and a live check.** Unit tests for the URL, paging to the end, empty versus broken,
   the date and the archive; an adapter test through `board_scans` and `DetailAdapter`; and
   sample boards in `tests/manual_tests/live_source_check.py`.

A new ATS platform needs no switch of its own. It is enabled by `ATS_INGESTER_ENABLED` and by
having boards in the catalog, and it delivers when `ATS_DELIVER` is on. Seeding the catalog is
the moment it goes live.

---

## Design decisions & rationale

- **All adapters feed one matcher.** Adapters normalize and preserve provenance; they do not own
  role-specific matching logic. The bot evaluates every source through the same calibrated role
  contract.
- **A query is a discovery hint, never a role label.** A job found by an HR query may still be
  unrelated, and a job found by a generic board feed may be a perfect HR match. Store the target ID
  for measurement without turning it into a gate.
- **Unknown stays unknown.** Planned normalization preserves unknown job type and field confidence;
  it must not invent full-time where source evidence is absent.
- **Vectorless is not rules-only.** A failed embedding may be retained for retry/audit, but the
  bot's personalized path will fail closed until valid current semantics or a validated fallback
  exists.

- **Tiered structured ingestion, not a browser/VLM agent.** The differentiation is fetching from
  **structured public JSON APIs** (Greenhouse/Lever/Ashby/SmartRecruiters/Workable/Breezy/
  Workday, plus India-native ATS). Structured feeds give **stable source IDs → free dedup** and
  real posting dates, at a fraction of the cost/fragility of driving a headless browser + VLM
  over rendered pages. Browser emulation is used only where a first-party HTTP surface requires
  browser fingerprints; Naukri and Wellfound remain browserless HTTP clients and do not launch a
  browser process. Browsers are used only where there is no HTTP alternative and are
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
- **Durable N+1 control.** Mandatory details are spent only after cheap list-stage gates and are
  leased from a bounded persistent queue. Completion is cached by source identity and revision;
  retries are isolated and capped.
- **Word-bounded regex, never substring.** `is_india` and the intern/fresher patterns are
  boundary-anchored (the airport-code removal above is the canonical example). An agent must not
  relax these to substring matches.
